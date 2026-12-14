"""Today's courier shipments: every Shiprocket / NimbusPost AWB with an
OUT FOR DELIVERY or RTO DELIVERED scan on one IST calendar day, with the real
warehouse 402 stock movements of that shipment beside it.

Read-only. Nothing here moves stock or decides eligibility: a courier status is
shown as a courier status, and "deducted" / "added back" come only from the
persisted shipment movements (`ims_shipment_movements`, the same rows the IMS
ledger links to). OUT FOR DELIVERY is not proof of a deduction and RTO DELIVERED
is not proof that sellable stock came back.

* Day: 00:00 to 24:00 IST of `day`, on the courier's own scan time
  (`shipment_events.event_timestamp`, stored as UTC), never the receipt time.
* One row per shipment (AWB): the latest relevant scan of that day, with both
  scan times kept. Separate AWBs of one order stay separate rows.
* Deliveries whose AWB matched no OMS shipment are never stored as shipment
  events, so they are listed separately from the webhook log (`unmatched`).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import ist_day_bounds_for_date
from app.db.tables import table_exists
from app.integrations.nimbuspost.normalizer import (
    normalize_tracking_status_code,
    parse_api_datetime,
)
from app.integrations.shiprocket.normalizer import normalize_shipment_status, tracking_time
from app.models.enums import ShipmentStatus, WebhookEventStatus
from app.models.ims import KIND_FINISHED, ImsBalance, ImsItem, ImsLedger
from app.models.ims_rto import ImsRtoReceipt
from app.models.ims_shipment_stock import (
    KIND_DEDUCTION,
    KIND_PRE_COUNT_RETURN,
    KIND_RESTORATION,
    STOCK_AWAITING_RETURN,
    STOCK_BLOCKED,
    STOCK_NEEDS_REVIEW,
    ImsShipmentAllocationLine,
    ImsShipmentMovement,
    ImsShipmentStock,
    ImsSkuUnitRule,
)
from app.models.integration import Integration, IntegrationCode, WebhookEvent
from app.models.inventory_architecture import Warehouse
from app.models.order import Order, OrderItem
from app.models.shipment import Shipment, ShipmentEvent
from app.services.courier_recovery_service import COURIERS, UNMATCHED
from app.services.ims_service import display_name
from app.services.ims_shipment_stock_service import (
    NIMBUSPOST_EVENT_SOURCES,
    WAREHOUSE_CODE,
    looks_like_test_data,
    relevant_event_filter,
)
from app.services.ims_shopify_delivered import STOCK_OUTERS, STOCK_UNIT

PICKED = ShipmentStatus.PICKED_UP  # the only stock trigger
RTO_DELIVERED = ShipmentStatus.RTO_DELIVERED
STATUS_FILTERS = {
    "picked_up": {PICKED}, "rto_delivered": {RTO_DELIVERED}, None: {PICKED, RTO_DELIVERED}
}
UNMATCHED_LIMIT = 500
# The business-verified SKU table, in warehouse Outers (`STOCK_OUTERS`):
# SKU -> (product, counting unit, Outers in one sale). Used here only to show the
# EXPECTED units of a parcel; it never moves stock by itself.
SKU_TABLE: dict[str, tuple[str, str, int]] = {
    sku: (name, STOCK_UNIT, units) for sku, (name, units) in STOCK_OUTERS.items()
}


def _event_status(event: ShipmentEvent) -> ShipmentStatus | None:
    """The same reading as the stock rules, history sources included."""
    if event.source in NIMBUSPOST_EVENT_SOURCES or event.source == "nimbuspost_sync":
        raw = event.raw_payload if isinstance(event.raw_payload, dict) else {}
        return normalize_tracking_status_code(str(raw.get("status_code") or "").strip())
    return normalize_shipment_status(event.status)


def _courier(source: str) -> str:
    return "NimbusPost" if source.startswith("nimbuspost") else "Shiprocket"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def scan_time(event: ShipmentEvent, status: ShipmentStatus | None = None) -> datetime:
    """When the parcel was really scanned. Shiprocket's SHIPPED update (a hub
    inscan, often hours later and after midnight) also reads as Picked Up, but
    its payload still lists the carrier's own "PICKED UP" scan with its time:
    that is the pickup. Anything else keeps the event's own time."""
    moment = event.event_timestamp
    if status == PICKED and isinstance(event.raw_payload, dict):
        for scan in event.raw_payload.get("scans") or []:
            if not isinstance(scan, dict):
                continue
            if str(scan.get("sr-status-label") or "").strip().upper() != "PICKED UP":
                continue
            found = tracking_time(str(scan.get("date") or "") or None)
            # Only an earlier time can be the real scan; a later one is no pickup.
            if found is not None and found < moment:
                moment = found
    return moment


async def _first_moments(
    session: AsyncSession, day: date, statuses: set[ShipmentStatus]
) -> dict[uuid.UUID, datetime]:
    """Shipments whose FIRST event of these statuses falls on `day` (IST), with
    that time. A parcel is picked up once: later scans that also read as Picked
    Up never move it to another day or change the pickup time."""
    start, end = ist_day_bounds_for_date(day)
    relevant = relevant_event_filter(statuses, include_history=True)
    # A hub scan can be stored a day or two after the pickup it reports.
    candidates = (
        select(ShipmentEvent.shipment_id)
        .where(
            relevant,
            ShipmentEvent.event_timestamp >= start,
            ShipmentEvent.event_timestamp < end + timedelta(days=2),
        )
        .distinct()
    )
    first: dict[uuid.UUID, datetime] = {}
    events = await session.execute(
        select(ShipmentEvent).where(ShipmentEvent.shipment_id.in_(candidates), relevant)
    )
    for event in events.scalars():
        mapped = _event_status(event)
        if mapped not in statuses:
            continue
        moment = scan_time(event, mapped)
        if event.shipment_id not in first or moment < first[event.shipment_id]:
            first[event.shipment_id] = moment
    return {sid: at for sid, at in first.items() if start <= at < end}


async def _count_shipments(session: AsyncSession, day: date, status: ShipmentStatus) -> int:
    return len(await _first_moments(session, day, {status}))


async def _ledger_today(session: AsyncSession, day: date) -> dict[str, dict[str, int]]:
    start, end = ist_day_bounds_for_date(day)
    rows = (
        await session.execute(
            select(
                ImsLedger.movement_type,
                func.count(),
                func.coalesce(func.sum(func.abs(ImsLedger.quantity_delta)), 0),
            )
            .join(Warehouse, Warehouse.id == ImsLedger.warehouse_id)
            .where(
                Warehouse.code == WAREHOUSE_CODE,
                ImsLedger.shipment_movement_id.is_not(None),
                ImsLedger.occurred_at >= start,
                ImsLedger.occurred_at < end,
            )
            .group_by(ImsLedger.movement_type)
        )
    ).all()
    found = {t: {"entries": int(n), "units": int(u)} for t, n, u in rows}
    empty = {"entries": 0, "units": 0}
    return {
        "deductions": found.get("shipment_out", empty),
        "additions": found.get("shipment_return_in", empty),
    }


async def warehouse_stock(session: AsyncSession, day: date) -> dict[str, Any]:
    """Warehouse 402 now: every finished stock record with a balance or with
    courier stock moved on `day`, its balance (in Outers) and what the courier
    automation deducted and added back that day. Read-only."""
    start, end = ist_day_bounds_for_date(day)
    moved = (
        select(
            ImsLedger.item_id.label("item_id"),
            func.coalesce(
                func.sum(
                    case((ImsLedger.movement_type == "shipment_out", -ImsLedger.quantity_delta))
                ),
                0,
            ).label("deducted"),
            func.coalesce(
                func.sum(
                    case(
                        (ImsLedger.movement_type == "shipment_return_in", ImsLedger.quantity_delta)
                    )
                ),
                0,
            ).label("added"),
        )
        .join(Warehouse, Warehouse.id == ImsLedger.warehouse_id)
        .where(
            Warehouse.code == WAREHOUSE_CODE,
            ImsLedger.shipment_movement_id.is_not(None),
            ImsLedger.occurred_at >= start,
            ImsLedger.occurred_at < end,
        )
        .group_by(ImsLedger.item_id)
        .subquery()
    )
    rows = (
        await session.execute(
            select(
                ImsItem.id,
                ImsItem.sku,
                ImsItem.name,
                func.coalesce(ImsBalance.quantity, 0),
                func.coalesce(moved.c.deducted, 0),
                func.coalesce(moved.c.added, 0),
            )
            .select_from(ImsItem)
            .join(Warehouse, Warehouse.code == WAREHOUSE_CODE)
            .outerjoin(
                ImsBalance,
                (ImsBalance.item_id == ImsItem.id) & (ImsBalance.warehouse_id == Warehouse.id),
            )
            .outerjoin(moved, moved.c.item_id == ImsItem.id)
            .where(
                ImsItem.kind == KIND_FINISHED,
                (func.coalesce(ImsBalance.quantity, 0) > 0) | moved.c.item_id.is_not(None),
            )
            .order_by(ImsItem.sku)
        )
    ).all()
    items = []
    for item_id, sku, name, quantity, deducted, added in rows:
        key = (sku or "").strip()
        product = STOCK_OUTERS.get(key, (None, 0))[0]
        items.append(
            {
                "item_id": str(item_id),
                "sku": key or None,
                "name": name,
                "product": product,
                "unit": STOCK_UNIT if product else None,
                "balance": int(quantity),
                "deducted": int(deducted),
                "added": int(added),
                # A bundle, a record without SKU or anything else the verified
                # table does not cover: shown, but never counted in the Outers total.
                "in_sku_table": product is not None,
            }
        )
    return {
        "day": day.isoformat(),
        "warehouse_code": WAREHOUSE_CODE,
        "items": items,
        "totals": {
            "balance": sum(i["balance"] for i in items if i["in_sku_table"]),
            "deducted": sum(i["deducted"] for i in items),
            "added": sum(i["added"] for i in items),
        },
    }


async def day_summary(session: AsyncSession, day: date) -> dict[str, Any]:
    """Counts for the summary box. Courier counts are shipments (distinct AWBs);
    stock counts are actual ledger rows written that day."""
    unmatched = await unmatched_deliveries(session, day)
    return {
        "day": day.isoformat(),
        "picked_up_shipments": await _count_shipments(session, day, PICKED),
        "rto_delivered_shipments": await _count_shipments(session, day, RTO_DELIVERED),
        **await _ledger_today(session, day),
        "unmatched_awbs": len(unmatched),
        "held_shipments": await _held(session),
    }


async def _held(session: AsyncSession) -> dict[str, Any]:
    """Shipments the automation is holding for a person, by reason (all days)."""
    rows = (
        await session.execute(
            select(ImsShipmentStock.reason_code, func.count())
            .where(ImsShipmentStock.status.in_((STOCK_BLOCKED, STOCK_NEEDS_REVIEW)))
            .group_by(ImsShipmentStock.reason_code)
        )
    ).all()
    by_reason = {reason or "unspecified": int(n) for reason, n in rows}
    return {"total": sum(by_reason.values()), "by_reason": by_reason}


def _unmatched_reading(
    code: str, payload: dict[str, Any]
) -> tuple[ShipmentStatus | None, datetime | None]:
    if code == IntegrationCode.NIMBUSPOST:
        status = normalize_tracking_status_code(str(payload.get("status_code") or "").strip())
        return status, parse_api_datetime(payload.get("event_time"))
    raw_status = (
        payload.get("current_status") or payload.get("shipment_status") or payload.get("status")
    )
    return normalize_shipment_status(str(raw_status or "")), tracking_time(
        str(payload.get("current_timestamp") or "") or None
    )


async def unmatched_deliveries(
    session: AsyncSession, day: date, statuses: set[ShipmentStatus] | None = None
) -> list[dict[str, Any]]:
    """Courier deliveries for the day whose AWB matched no OMS shipment, one
    entry per courier and AWB (latest first). Only identifiers, status and time
    are read from the payload, which also carries customer details."""
    statuses = statuses or {PICKED, RTO_DELIVERED}
    start, end = ist_day_bounds_for_date(day)
    rows = (
        await session.execute(
            select(Integration.code, WebhookEvent.payload, WebhookEvent.received_at)
            .join(Integration, Integration.id == WebhookEvent.integration_id)
            .where(
                Integration.code.in_(list(COURIERS)),
                WebhookEvent.status == WebhookEventStatus.IGNORED,
                WebhookEvent.error_message.like(f"{UNMATCHED}%"),
                # Received around the day; the courier's own time decides below.
                WebhookEvent.received_at >= start - timedelta(days=1),
                WebhookEvent.received_at < end + timedelta(days=1),
            )
        )
    ).all()
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for code, payload, received_at in rows:
        body = payload if isinstance(payload, dict) else {}
        status, when = _unmatched_reading(code, body)
        if status not in statuses:
            continue
        moment = when or received_at
        if moment is None or not (start <= moment < end):
            continue
        awb = str(body.get("awb") or body.get("awb_code") or body.get("awb_number") or "").strip()
        key = (code, awb or f"no-awb-{id(body)}")
        entry = found.get(key)
        if entry is None or moment > datetime.fromisoformat(entry["event_at"]):
            courier_order = body.get("order_id") or body.get("order_number")
            found[key] = {
                "courier": COURIERS[code],
                "awb": awb or None,
                "courier_order": str(courier_order) if courier_order else None,
                "latest_status": status.value,
                "event_at": moment.isoformat(),
                "time_from_courier": when is not None,
                "deliveries": (entry["deliveries"] + 1) if entry else 1,
            }
        else:
            entry["deliveries"] += 1
    return sorted(found.values(), key=lambda e: e["event_at"], reverse=True)[:UNMATCHED_LIMIT]


async def day_shipments(
    session: AsyncSession,
    day: date,
    *,
    status: str | None = None,
    q: str | None = None,
    page: int = 1,
    page_size: int = 25,
) -> dict[str, Any]:
    statuses = STATUS_FILTERS[status]
    first = await _first_moments(session, day, statuses)
    stmt = (
        select(Shipment.id.label("shipment_id"))
        .outerjoin(Order, Order.id == Shipment.order_id)
        .where(Shipment.id.in_(list(first)))
    )
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Shipment.awb.ilike(like), Order.order_number.ilike(like)))
    found = [r.shipment_id for r in (await session.execute(stmt)).all()]
    found.sort(key=lambda sid: (first[sid], str(sid)), reverse=True)
    total = len(found)
    ids = found[(page - 1) * page_size : page * page_size]
    items = await _rows(session, day, ids) if ids else []
    return {
        "day": day.isoformat(),
        "status": status,
        "items": items,
        "total_items": total,
        "page": page,
        "page_size": page_size,
        "unmatched": await unmatched_deliveries(session, day, statuses),
    }


async def _rows(session: AsyncSession, day: date, ids: list[uuid.UUID]) -> list[dict[str, Any]]:
    """Everything a page of rows needs, in a fixed number of queries."""
    events = (
        (
            await session.execute(
                select(ShipmentEvent)
                .where(
                    ShipmentEvent.shipment_id.in_(ids),
                    relevant_event_filter({PICKED, RTO_DELIVERED}, include_history=True),
                )
                .order_by(ShipmentEvent.event_timestamp)
            )
        )
        .scalars()
        .all()
    )
    scans: dict[uuid.UUID, dict[str, Any]] = defaultdict(dict)
    for event in events:
        mapped = _event_status(event)
        if mapped not in (PICKED, RTO_DELIVERED):
            continue
        entry = scans[event.shipment_id]
        key = "picked_up_at" if mapped == PICKED else "rto_delivered_at"
        # The first such scan is the pickup (or the return); later ones repeat it.
        moment = scan_time(event, mapped)
        if entry.get(key) is None or moment < entry[key]:
            entry[key] = moment
        if entry.get("event_at") is None or event.event_timestamp >= entry["event_at"]:
            entry.update(event_at=event.event_timestamp, status=mapped, source=event.source)

    shipments = {
        s.id: (s, number)
        for s, number in (
            await session.execute(
                select(Shipment, Order.order_number)
                .outerjoin(Order, Order.id == Shipment.order_id)
                .where(Shipment.id.in_(ids))
            )
        ).all()
    }
    order_ids = {s.order_id for s, _ in shipments.values() if s.order_id}
    lines: dict[uuid.UUID, list[OrderItem]] = defaultdict(list)
    for item in (
        await session.execute(
            select(OrderItem)
            .where(OrderItem.order_id.in_(order_ids))
            .order_by(OrderItem.created_at)
        )
    ).scalars():
        lines[item.order_id].append(item)
    parcels = dict(
        (
            await session.execute(
                select(Shipment.order_id, func.count())
                .where(Shipment.order_id.in_(order_ids))
                .group_by(Shipment.order_id)
            )
        ).all()
    )
    in_parcel: dict[uuid.UUID, dict[uuid.UUID, int]] = defaultdict(dict)
    for a in (
        await session.execute(
            select(ImsShipmentAllocationLine).where(ImsShipmentAllocationLine.shipment_id.in_(ids))
        )
    ).scalars():
        in_parcel[a.shipment_id][a.order_item_id] = a.quantity
    skus = {(i.sku or "").strip() for rows in lines.values() for i in rows} - {""}
    mapped_skus = (
        {
            sku
            for (sku,) in (
                await session.execute(
                    select(ImsSkuUnitRule.sku)
                    .where(ImsSkuUnitRule.sku.in_(skus), ImsSkuUnitRule.revoked_at.is_(None))
                    .distinct()
                )
            ).all()
        }
        if skus
        else set()
    )
    moved: dict[uuid.UUID, dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: {KIND_DEDUCTION: [], KIND_RESTORATION: [], KIND_PRE_COUNT_RETURN: []}
    )
    for movement, item in (
        await session.execute(
            select(ImsShipmentMovement, ImsItem)
            .join(ImsItem, ImsItem.id == ImsShipmentMovement.ims_item_id)
            .join(Warehouse, Warehouse.id == ImsShipmentMovement.warehouse_id)
            .where(ImsShipmentMovement.shipment_id.in_(ids), Warehouse.code == WAREHOUSE_CODE)
            .order_by(ImsShipmentMovement.created_at)
        )
    ).all():
        moved[movement.shipment_id][movement.movement_kind].append(
            {
                "product": display_name(item),
                "sku": item.sku,
                "quantity": movement.quantity,
                "count_unit": movement.count_unit,
                "at": _iso(movement.created_at),
            }
        )
    states = {
        st.shipment_id: st
        for st in (
            await session.execute(
                select(ImsShipmentStock).where(ImsShipmentStock.shipment_id.in_(ids))
            )
        ).scalars()
    }
    receipts: set[uuid.UUID] = set()
    if await table_exists(session, ImsRtoReceipt.id):
        receipts = set(
            (
                await session.execute(
                    select(ImsRtoReceipt.shipment_id).where(ImsRtoReceipt.shipment_id.in_(ids))
                )
            ).scalars()
        )

    out = []
    for sid in ids:
        if sid not in shipments:
            continue
        shipment, number = shipments[sid]
        scan = scans.get(sid, {})
        state = states.get(sid)
        deducted = moved[sid][KIND_DEDUCTION]
        added = moved[sid][KIND_RESTORATION] + moved[sid][KIND_PRE_COUNT_RETURN]
        order_lines = lines.get(shipment.order_id, [])
        if deducted and added:
            stock_status = "rto_added"
        elif added:
            stock_status = "rto_added_before_count"
        elif deducted and state is not None and state.return_confirmed_at is not None:
            stock_status = "rto_received_nothing_sellable"
        elif deducted and state is not None and state.status == STOCK_AWAITING_RETURN:
            stock_status = "rto_awaiting_receipt"
        elif deducted:
            stock_status = "deducted"
        elif sid in receipts:
            stock_status = "rto_received_without_deduction"
        elif state is not None:
            stock_status = "not_deducted"
        else:
            stock_status = "no_movement"
        unmapped = sorted(
            {(i.sku or "").strip() for i in order_lines if (i.sku or "").strip()} - mapped_skus
        )
        issues = []
        if not order_lines:
            issues.append("no_order_lines")
        if any(not (i.sku or "").strip() for i in order_lines):
            issues.append("empty_sku")
        if unmapped:
            issues.append("sku_not_mapped")
        if parcels.get(shipment.order_id, 0) > 1:
            issues.append("multi_parcel_order")
        expected: dict[tuple[str, str], int] = defaultdict(int)
        for i in order_lines:
            known = SKU_TABLE.get((i.sku or "").strip())
            if known is None:
                continue
            quantity = in_parcel[sid].get(i.id, i.quantity)
            expected[(known[0], known[1])] += quantity * known[2]
        if any(
            (i.sku or "").strip() and (i.sku or "").strip() not in SKU_TABLE for i in order_lines
        ):
            issues.append("not_in_sku_table")
        event_at = scan.get("event_at")
        out.append(
            {
                "shipment_id": str(sid),
                "order_number": number,
                "awb": shipment.awb,
                "courier": _courier(scan.get("source", "")) if scan else None,
                "latest_status": scan["status"].value if scan.get("status") else None,
                "event_at": _iso(event_at),
                "picked_up_at": _iso(scan.get("picked_up_at")),
                "rto_delivered_at": _iso(scan.get("rto_delivered_at")),
                "lines": [
                    {
                        "product": i.product_name,
                        "sku": (i.sku or "").strip() or None,
                        "ordered_quantity": i.quantity,
                        "in_this_parcel": in_parcel[sid].get(i.id),
                        "sku_mapped": (i.sku or "").strip() in mapped_skus,
                    }
                    for i in order_lines
                ],
                "expected": [
                    {"product": product, "unit": unit, "units": units}
                    for (product, unit), units in expected.items()
                ],
                "deducted": deducted,
                "added": added,
                "stock_status": stock_status,
                "stock_reason": (state.reason_code or state.status) if state is not None else None,
                "unmapped_skus": unmapped,
                "issues": issues,
                "parcels_for_order": parcels.get(shipment.order_id, 0),
                "looks_like_test_data": looks_like_test_data(number, shipment.awb),
            }
        )
    return out
