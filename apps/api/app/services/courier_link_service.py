"""Staff linking of an unmatched Shiprocket AWB to ONE chosen parcel, and undoing it.

Nothing is chosen by order number alone: staff pick the OMS shipment (or say it
is a new parcel). Linking removes any earlier contents confirmation of that
shipment, so the stock automation holds the parcel until a person confirms it
again. Unlinking is refused once stock has moved; it keeps every stored scan,
marked so it no longer counts.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.integrations.entity_sync import _resolve_order_by_channel_order_id
from app.integrations.shiprocket.normalizer import extract_webhook_shipment_identifiers
from app.models.audit_log import AuditLog
from app.models.auth import User
from app.models.enums import OrderStatus, ShipmentStatus, WebhookEventStatus
from app.models.ims_shipment_stock import (
    STOCK_AWAITING_TRIGGER,
    ImsShipmentAllocationLine,
    ImsShipmentMovement,
    ImsShipmentStock,
)
from app.models.integration import Integration, IntegrationCode, WebhookEvent
from app.models.inventory import InventoryMovement, InventoryMovementType
from app.models.mixins import SourceSystem
from app.models.order import Order, OrderItem
from app.models.shipment import Shipment, ShipmentEvent
from app.repositories.shipment import ShipmentRepository
from app.services.audit_service import AuditService
from app.services.courier_recovery_service import UNMATCHED, needs_action_condition
from app.services.ims_shipment_stock_service import ShipmentStockService

LINKED = "courier.awb_linked"
UNLINKED = "courier.awb_unlinked"
UNLINKED_SOURCE = "unlinked:shiprocket_webhook"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


async def _open_delivery(session: AsyncSession, webhook_event_id: uuid.UUID) -> WebhookEvent:
    row = (
        await session.execute(
            select(WebhookEvent, Integration.code)
            .join(Integration, Integration.id == WebhookEvent.integration_id)
            .where(WebhookEvent.id == webhook_event_id, needs_action_condition())
        )
    ).first()
    if row is None:
        raise NotFoundError("This delivery is not waiting for review. Reload the list.")
    if row[1] != IntegrationCode.SHIPROCKET:
        raise ValidationError("Only Shiprocket deliveries can be linked here.")
    return row[0]


def _identifiers(event: WebhookEvent) -> dict[str, str | None]:
    ids = extract_webhook_shipment_identifiers(event.payload)
    if not ids["awb"]:
        raise ValidationError("This delivery names no AWB, so it cannot be linked.")
    return ids


async def _order(session: AsyncSession, order_number: str) -> Order:
    order = await _resolve_order_by_channel_order_id(session, order_number.strip())
    if order is None:
        raise NotFoundError("No order with that number.")
    return order


async def _allocation(session: AsyncSession, shipment_id: uuid.UUID) -> list:
    return list(
        (
            await session.execute(
                select(ImsShipmentAllocationLine)
                .where(ImsShipmentAllocationLine.shipment_id == shipment_id)
                .order_by(ImsShipmentAllocationLine.sku)
            )
        ).scalars()
    )


async def _stock_state(session: AsyncSession, shipment_id: uuid.UUID) -> ImsShipmentStock | None:
    return (
        await session.execute(
            select(ImsShipmentStock)
            .where(ImsShipmentStock.shipment_id == shipment_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _has_stock_movement(session: AsyncSession, shipment_id: uuid.UUID) -> bool:
    found = await session.execute(
        select(ImsShipmentMovement.id)
        .where(ImsShipmentMovement.shipment_id == shipment_id)
        .limit(1)
    )
    return found.first() is not None


async def _why_not(
    session: AsyncSession, shipment: Shipment, ids: dict[str, str | None]
) -> str | None:
    """Why this shipment cannot take the AWB, or None."""
    if shipment.current_status == ShipmentStatus.CANCELLED:
        return "The shipment is cancelled."
    if shipment.awb:
        return f"It already has AWB {shipment.awb}."
    if shipment.source_system == SourceSystem.NIMBUSPOST:
        return "It is a NimbusPost shipment."
    sr_id = ids["shiprocket_shipment_id"]
    if sr_id and shipment.shiprocket_shipment_id and shipment.shiprocket_shipment_id != sr_id:
        return "It belongs to a different Shiprocket shipment."
    if await _has_stock_movement(session, shipment.id):
        return "Stock has already moved for it."
    state = await _stock_state(session, shipment.id)
    if state is not None and (state.manual_handled_at or state.return_confirmed_at):
        return "Its stock has already been settled by staff."
    return None


async def candidates(
    session: AsyncSession, webhook_event_id: uuid.UUID, order_number: str
) -> dict[str, Any]:
    """The order and each of its shipments, with what staff need to choose."""
    ids = _identifiers(await _open_delivery(session, webhook_event_id))
    order = await _order(session, order_number)
    cancelled = order.status == OrderStatus.CANCELLED
    items = (
        await session.execute(
            select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.sku)
        )
    ).scalars()
    rows = []
    for shipment in await ShipmentRepository(session).list_for_order(order.id):
        why = "The order is cancelled." if cancelled else await _why_not(session, shipment, ids)
        state = await _stock_state(session, shipment.id)
        rows.append(
            {
                "shipment_id": str(shipment.id),
                "reference": shipment.external_id,
                "shiprocket_shipment_id": shipment.shiprocket_shipment_id,
                "awb": shipment.awb,
                "courier_status": shipment.current_status.value,
                "source": shipment.source_system,
                "contents": [
                    {"sku": a.sku, "quantity": a.quantity}
                    for a in await _allocation(session, shipment.id)
                ],
                "contents_confirmed_at": _iso(state.contents_confirmed_at) if state else None,
                "selectable": why is None,
                "why_not": why,
            }
        )
    return {
        "awb": ids["awb"],
        "order": {
            "id": str(order.id),
            "order_number": order.order_number,
            "status": order.status.value,
            "cancelled": cancelled,
        },
        "order_items": [
            {"sku": i.sku, "product_name": i.product_name, "quantity": i.quantity} for i in items
        ],
        "shipments": sorted(rows, key=lambda r: (not r["selectable"], r["reference"] or "")),
        "can_create_new": not cancelled,
    }


async def link(
    session: AsyncSession,
    webhook_event_id: uuid.UUID,
    order_number: str,
    *,
    shipment_id: uuid.UUID | None,
    new_parcel: bool,
    actor: User,
) -> dict[str, Any]:
    from app.services import courier_activity_service

    if settings.SHOPIFY_LIVE_MODE:
        raise ConflictError("Live mode does not store shipments.")
    if (shipment_id is None) == (not new_parcel):
        raise ValidationError("Choose one shipment, or say that this is a new parcel.")
    actor_id = actor.id
    try:
        event = await _open_delivery(session, webhook_event_id)
        ids = _identifiers(event)
        awb = ids["awb"]
        order = await _order(session, order_number)
        if order.status == OrderStatus.CANCELLED:
            raise ConflictError("The order is cancelled.")
        repo = ShipmentRepository(session)
        if await repo.get_by_awb(awb) is not None:
            raise ConflictError("This AWB is already on a shipment. Use Retry instead.")
        sr_id = ids["shiprocket_shipment_id"]
        if sr_id and any(
            s.shiprocket_shipment_id == sr_id and s.id != shipment_id
            for s in await repo.list_for_order(order.id)
        ):
            raise ConflictError("That Shiprocket shipment is another shipment of this order.")
        if new_parcel:
            shipment = Shipment(
                order_id=order.id,
                source_system=SourceSystem.SHIPROCKET,
                # Without a Shiprocket id the AWB is the key; the shipment sync
                # adopts this row when it learns the id.
                external_id=sr_id or awb,
                shiprocket_shipment_id=sr_id,
                awb=awb,
            )
            session.add(shipment)
            previous: dict[str, Any] = {}
        else:
            shipment = await repo.get_by_id(shipment_id)
            if shipment is None or shipment.order_id != order.id:
                raise ValidationError("That shipment does not belong to this order.")
            why = await _why_not(session, shipment, ids)
            if why:
                raise ConflictError(why)
            previous = {
                "shiprocket_shipment_id": shipment.shiprocket_shipment_id,
                "current_status": shipment.current_status.value,
                "pickup_date": _iso(shipment.pickup_date),
                "actual_delivery_date": _iso(shipment.actual_delivery_date),
            }
        # An earlier confirmation described a parcel without this AWB: it must
        # be made again before any stock can move.
        contents: list[dict[str, Any]] = []
        if not new_parcel:
            state = await ShipmentStockService(session)._lock(shipment)  # noqa: SLF001
            for line in await _allocation(session, shipment.id):
                contents.append({"sku": line.sku, "quantity": line.quantity})
                await session.delete(line)
            state.contents_confirmed_at = None
            state.contents_confirmed_by = None
            state.status, state.reason_code, state.reason_detail = (
                STOCK_AWAITING_TRIGGER,
                None,
                None,
            )
            state.awb = awb
            shipment.awb = awb
            if sr_id and not shipment.shiprocket_shipment_id:
                shipment.shiprocket_shipment_id = sr_id
        await session.flush()
        order_label, linked_id = order.order_number, shipment.id
        await AuditService(session).record(
            user=await session.get(User, actor_id),
            action=LINKED,
            entity_type="shipment",
            entity_id=str(linked_id),
            previous_value={**previous, "contents": contents},
            new_value={
                "awb": awb,
                "order_number": order_label,
                "created_shipment": new_parcel,
                "webhook_event_id": str(webhook_event_id),
            },
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    result = await courier_activity_service.replay(
        session, webhook_event_id, await session.get(User, actor_id)
    )
    return {
        **result,
        "shipment_id": str(linked_id),
        "contents_need_confirmation": True,
        "contents_cleared": contents,
    }


async def _last_link(session: AsyncSession, shipment_id: uuid.UUID) -> AuditLog | None:
    """The link still in force for a shipment, or None."""
    rows = (
        await session.execute(
            select(AuditLog).where(
                AuditLog.entity_type == "shipment",
                AuditLog.entity_id == str(shipment_id),
                AuditLog.action.in_((LINKED, UNLINKED)),
            )
        )
    ).scalars()
    links, undone = [], set()
    for row in rows:
        if row.action == LINKED:
            links.append(row)
        else:
            undone.add((row.previous_value or {}).get("link_id"))
    active = [row for row in links if str(row.id) not in undone]
    return max(active, key=lambda r: r.created_at) if active else None


async def recent_links(session: AsyncSession, limit: int = 25) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(AuditLog)
            .where(AuditLog.action == LINKED)
            .order_by(AuditLog.created_at.desc())
            .limit(limit)
        )
    ).scalars()
    out = []
    for row in list(rows):
        shipment_id = uuid.UUID(row.entity_id)
        current = await _last_link(session, shipment_id)
        if current is None or current.id != row.id:
            continue
        values = row.new_value or {}
        out.append(
            {
                "shipment_id": row.entity_id,
                "awb": values.get("awb"),
                "order_number": values.get("order_number"),
                "linked_at": _iso(row.created_at),
                "can_unlink": not await _has_stock_movement(session, shipment_id),
            }
        )
    return out


async def unlink(
    session: AsyncSession, shipment_id: uuid.UUID, reason: str, actor: User
) -> dict[str, Any]:
    reason = reason.strip()
    if len(reason) < 3:
        raise ValidationError("Say why this link is being removed.")
    actor_id = actor.id
    try:
        repo = ShipmentRepository(session)
        shipment = await repo.get_by_id(shipment_id)
        if shipment is None:
            raise NotFoundError("Shipment not found.")
        link_row = await _last_link(session, shipment_id)
        if link_row is None:
            raise ConflictError("This shipment has no staff link to remove.")
        values, previous = link_row.new_value or {}, link_row.previous_value or {}
        awb = values.get("awb")
        if shipment.awb != awb:
            raise ConflictError("The shipment's AWB changed after linking. Check it by hand.")
        state = await ShipmentStockService(session)._lock(shipment)  # noqa: SLF001
        if await _has_stock_movement(session, shipment_id):
            raise ConflictError(
                "Warehouse stock has already moved for this parcel. Record a return or a "
                "stock adjustment instead of unlinking."
            )
        if state.return_confirmed_at or state.manual_handled_at:
            raise ConflictError("This parcel's stock was already settled by staff.")
        events = (
            await session.execute(
                select(ShipmentEvent).where(
                    ShipmentEvent.shipment_id == shipment_id,
                    ShipmentEvent.source == "shiprocket_webhook",
                )
            )
        ).scalars()
        withdrawn = 0
        for stored in events:
            raw = stored.raw_payload if isinstance(stored.raw_payload, dict) else {}
            if str(raw.get("awb") or raw.get("awb_code") or "").strip() == awb:
                stored.source = UNLINKED_SOURCE  # kept, but no longer counts
                withdrawn += 1
        for line in await _allocation(session, shipment_id):
            await session.delete(line)
        state.contents_confirmed_at = None
        state.contents_confirmed_by = None
        state.status, state.reason_code, state.reason_detail = STOCK_AWAITING_TRIGGER, None, None
        state.ofd_at, state.rto_delivered_at, state.scan_count, state.awb = None, None, 0, None
        dispatched = (
            await session.execute(
                select(InventoryMovement.id)
                .where(
                    InventoryMovement.shipment_id == shipment_id,
                    InventoryMovement.movement_type == InventoryMovementType.DISPATCH,
                )
                .limit(1)
            )
        ).first() is not None
        shipment.awb = None
        if values.get("created_shipment"):
            shipment.external_id = f"unlinked:{shipment.id}"
            shipment.shiprocket_shipment_id = None
            shipment.current_status = ShipmentStatus.CANCELLED
        else:
            shipment.shiprocket_shipment_id = previous.get("shiprocket_shipment_id")
            shipment.current_status = ShipmentStatus(previous["current_status"])
            shipment.pickup_date = _parse(previous.get("pickup_date"))
            shipment.actual_delivery_date = _parse(previous.get("actual_delivery_date"))
        # The deliveries for this AWB go back to review.
        deliveries = (
            await session.execute(
                select(WebhookEvent)
                .join(Integration, Integration.id == WebhookEvent.integration_id)
                .where(
                    Integration.code == IntegrationCode.SHIPROCKET,
                    WebhookEvent.external_resource_id == awb,
                    WebhookEvent.status == WebhookEventStatus.PROCESSED,
                )
            )
        ).scalars()
        reopened = 0
        for delivery in deliveries:
            delivery.status = WebhookEventStatus.IGNORED
            delivery.error_message = f"{UNMATCHED}unlinked_by_staff"
            reopened += 1
        result = {
            "awb": awb,
            "scans_withdrawn": withdrawn,
            "deliveries_reopened": reopened,
            "oms_box_inventory_was_reduced": dispatched,
        }
        await AuditService(session).record(
            user=await session.get(User, actor_id),
            action=UNLINKED,
            entity_type="shipment",
            entity_id=str(shipment_id),
            previous_value={"link_id": str(link_row.id), "awb": awb},
            new_value={**result, "reason": reason[:500]},
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return result
