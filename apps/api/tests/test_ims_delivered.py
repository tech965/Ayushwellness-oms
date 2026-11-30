"""Stock Delivered: read-only shipment visibility (`app.services.ims_delivered_service`)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from app.models.courier import Courier
from app.models.enums import IntegrationStatus, IntegrationType, ShipmentStatus
from app.models.ims import ImsBalance, ImsLedger
from app.models.integration import Integration
from app.models.inventory import InventoryMovement
from app.models.order import Order, OrderItem
from app.models.product import Product, ProductVariant
from app.models.shipment import Shipment, ShipmentEvent
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

READ = ["ims.read"]
URL = "/api/v1/ims/delivered"
T0 = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)


async def _variant(db: AsyncSession, title: str, sku: str, override: str | None = None):
    product = Product(title=title, title_override=override, status="active", source_system="manual")
    db.add(product)
    await db.flush()
    variant = ProductVariant(
        product_id=product.id,
        sku=sku,
        title="Default Title",
        price=Decimal("1"),
        status="active",
        source_system="manual",
    )
    db.add(variant)
    await db.flush()
    return variant


async def _order(db: AsyncSession, number: str, lines: list[tuple]) -> Order:
    """lines: (sku, raw line name, quantity, variant or None)"""
    order = Order(order_number=number, order_datetime=T0, source_system="manual")
    db.add(order)
    await db.flush()
    for sku, name, qty, variant in lines:
        db.add(
            OrderItem(
                order_id=order.id,
                sku=sku,
                product_name=name,
                quantity=qty,
                product_variant_id=variant.id if variant else None,
                unit_price=Decimal("10"),
                total_amount=Decimal("10") * qty,
                source_system="manual",
            )
        )
    await db.flush()
    return order


async def _shipment(
    db: AsyncSession,
    order: Order,
    awb: str,
    status: ShipmentStatus,
    *,
    courier: Courier | None = None,
    pickup: datetime | None = None,
    delivered: datetime | None = None,
    events=(),
) -> Shipment:
    shipment = Shipment(
        order_id=order.id,
        awb=awb,
        source_system="manual",
        current_status=status,
        courier_id=courier.id if courier else None,
        pickup_date=pickup,
        actual_delivery_date=delivered,
    )
    db.add(shipment)
    await db.flush()
    for raw_status, when in events:
        db.add(
            ShipmentEvent(
                shipment_id=shipment.id,
                status=raw_status,
                event_timestamp=when,
                description=f"{raw_status} scan",
                location="Hub",
                source="shiprocket",
            )
        )
    await db.commit()
    return shipment


async def _get(client, query: str = "") -> dict:
    r = await client.get(f"{URL}?page_size=100{query}")
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _by_awb(data: dict) -> dict:
    return {row["awb"]: row for row in data["items"]}


async def test_single_shipment_order_shows_contents_based_on_order_items(
    db_session, make_authenticated_client
):
    client = await make_authenticated_client(db_session, permission_codes=READ, email="d1@x.com")
    gummy = await _variant(db_session, "Shopify Gummy Title", "GM-1", override="Beauty Gummies")
    masala = await _variant(db_session, "Herbal Masala", "HM-1")
    courier = Courier(name="Delhivery", code="delhivery-t", source_system="manual")
    db_session.add(courier)
    order = await _order(
        db_session,
        "#A1",
        [
            ("GM-1", "raw gummy line", 2, gummy),
            ("GM-1", "raw gummy line again", 1, gummy),  # repeated line, same product
            ("HM-1", "raw masala line", 3, masala),
            ("OLD-1", "Unlinked Product", 1, None),
        ],
    )
    await _shipment(
        db_session,
        order,
        "AWB-1",
        ShipmentStatus.DELIVERED,
        courier=courier,
        pickup=T0 + timedelta(days=1),
        delivered=T0 + timedelta(days=3),
        events=[
            ("Pickup Scheduled", T0),
            ("Picked Up", T0 + timedelta(hours=5)),
            ("In Transit", T0 + timedelta(days=1)),
            ("Delivered", T0 + timedelta(days=3)),
        ],
    )

    row = _by_awb(await _get(client))["AWB-1"]
    assert row["contents_from_order_items"] is True
    assert row["order_number"] == "#A1" and row["courier_name"] == "Delhivery"
    assert row["warehouse_code"] == "402" and row["status_group"] == "delivered"
    assert [
        (line["product_name"], line["quantity"], line["order_lines"]) for line in row["lines"]
    ] == [("Beauty Gummies", 3, 2), ("Herbal Masala", 3, 1), ("Unlinked Product", 1, 1)]
    assert [line["in_catalogue"] for line in row["lines"]] == [True, True, False]
    assert row["dispatched_quantity"] == 7  # 2 + 1 + 3 + 1, each line counted once
    # dispatch = the actual pickup scan, not the stored pickup date
    assert row["dispatch_date"] == (T0 + timedelta(hours=5)).isoformat().replace("+00:00", "+00:00")
    assert row["dispatch_date_source"] == "pickup_scan"
    assert row["delivered_date"].startswith("2026-11-23")
    assert row["latest_event"]["status"] == "Delivered" and row["event_count"] == 4


async def test_split_order_never_assigns_order_lines_to_an_awb(
    db_session, make_authenticated_client
):
    client = await make_authenticated_client(db_session, permission_codes=READ, email="d2@x.com")
    order = await _order(db_session, "#S1", [("C-1", "Product C", 5, None)])
    await _shipment(db_session, order, "AWB-S-A", ShipmentStatus.CANCELLED)
    await _shipment(db_session, order, "AWB-S-B", ShipmentStatus.IN_TRANSIT, pickup=T0)

    rows = _by_awb(await _get(client))
    assert set(rows) == {"AWB-S-A", "AWB-S-B"}  # every AWB is visible
    for row in rows.values():
        assert row["contents_from_order_items"] is False
        assert row["dispatched_quantity"] is None
        assert row["shipments_for_order"] == 2
        assert [(line["product_name"], line["quantity"]) for line in row["lines"]] == [
            ("Product C", 5)
        ]


async def test_dispatch_date_falls_back_honestly(db_session, make_authenticated_client):
    client = await make_authenticated_client(db_session, permission_codes=READ, email="d3@x.com")
    missed = await _order(db_session, "#F1", [("X", "X", 1, None)])
    await _shipment(
        db_session,
        missed,
        "AWB-F1",
        ShipmentStatus.IN_TRANSIT,
        events=[("In Transit", T0 + timedelta(hours=9))],
    )
    record_only = await _order(db_session, "#F2", [("Y", "Y", 1, None)])
    await _shipment(db_session, record_only, "AWB-F2", ShipmentStatus.IN_TRANSIT, pickup=T0)
    nothing = await _order(db_session, "#F3", [("Z", "Z", 1, None)])
    await _shipment(db_session, nothing, "AWB-F3", ShipmentStatus.PENDING)

    rows = _by_awb(await _get(client))
    assert rows["AWB-F1"]["dispatch_date_source"] == "first_later_scan"
    assert rows["AWB-F2"]["dispatch_date_source"] == "shipment_record"
    assert rows["AWB-F3"]["dispatch_date"] is None
    assert rows["AWB-F3"]["dispatch_date_source"] == "not_available"
    assert rows["AWB-F3"]["delivered_date"] is None and rows["AWB-F3"]["latest_event"] is None


async def test_summary_filters_search_and_pagination(db_session, make_authenticated_client):
    client = await make_authenticated_client(db_session, permission_codes=READ, email="d4@x.com")
    fast = Courier(name="Bluedart", code="bd-t", source_system="manual")
    slow = Courier(name="Xpressbees", code="xb-t", source_system="manual")
    db_session.add_all([fast, slow])
    await db_session.flush()
    gummy = await _variant(db_session, "Sleep Gummies", "SG-1")
    statuses = [
        ShipmentStatus.PICKED_UP,
        ShipmentStatus.IN_TRANSIT,
        ShipmentStatus.OUT_FOR_DELIVERY,
        ShipmentStatus.DELIVERED,
        ShipmentStatus.DELIVERED,
        ShipmentStatus.NDR,
        ShipmentStatus.RTO_INITIATED,
        ShipmentStatus.RTO_DELIVERED,
        ShipmentStatus.PENDING,
    ]
    for n, status in enumerate(statuses):
        order = await _order(db_session, f"#P{n}", [("SG-1", "line", 1, gummy if n == 3 else None)])
        await _shipment(
            db_session,
            order,
            f"AWB-P{n}",
            status,
            courier=fast if n % 2 else slow,
            pickup=T0 + timedelta(days=n) if status != ShipmentStatus.PENDING else None,
            delivered=T0 + timedelta(days=n + 1) if status == ShipmentStatus.DELIVERED else None,
        )

    data = await _get(client)
    assert data["total_items"] == 9
    assert data["summary"] == {
        "pending": 1,
        "dispatched": 1,
        "in_transit": 1,
        "out_for_delivery": 1,
        "delivered": 2,
        "ndr": 1,
        "rto": 2,
        "cancelled": 0,
    }

    rto = await _get(client, "&status=rto")
    assert sorted(_by_awb(rto)) == ["AWB-P6", "AWB-P7"]
    assert rto["summary"]["delivered"] == 2  # cards ignore the status filter

    assert sorted(_by_awb(await _get(client, f"&courier_id={fast.id}"))) == [
        "AWB-P1",
        "AWB-P3",
        "AWB-P5",
        "AWB-P7",
    ]
    assert list(_by_awb(await _get(client, "&q=sleep gummies"))) == ["AWB-P3"]  # catalogue name
    assert list(_by_awb(await _get(client, "&q=%23P5"))) == ["AWB-P5"]  # order number
    assert list(_by_awb(await _get(client, "&q=awb-p8"))) == ["AWB-P8"]  # AWB

    dispatched = await _get(client, "&date_field=dispatch&date_from=2026-11-22&date_to=2026-11-23")
    assert sorted(_by_awb(dispatched)) == ["AWB-P2", "AWB-P3"]
    delivered = await _get(client, "&date_field=delivered&date_from=2026-11-24&date_to=2026-11-25")
    assert sorted(_by_awb(delivered)) == ["AWB-P3", "AWB-P4"]

    first = (await client.get(f"{URL}?page_size=4&page=1")).json()["data"]
    third = (await client.get(f"{URL}?page_size=4&page=3")).json()["data"]
    assert (len(first["items"]), len(third["items"]), first["total_items"]) == (4, 1, 9)
    assert (await client.get(f"{URL}?status=lost")).status_code == 422


async def test_timeline_couriers_and_tracking_source(db_session, make_authenticated_client):
    client = await make_authenticated_client(db_session, permission_codes=READ, email="d5@x.com")
    courier = Courier(name="Delhivery", code="dl-t2", source_system="manual")
    unused = Courier(name="Never Used", code="nu-t", source_system="manual")
    db_session.add_all([courier, unused])
    db_session.add(
        Integration(
            name="Shiprocket",
            code="shiprocket",
            type=IntegrationType.COURIER,
            status=IntegrationStatus.ERROR,
            last_failure_message="token expired",
        )
    )
    order = await _order(db_session, "#T1", [("A", "A", 1, None)])
    shipment = await _shipment(
        db_session,
        order,
        "AWB-T1",
        ShipmentStatus.IN_TRANSIT,
        courier=courier,
        events=[("Picked Up", T0), ("In Transit", T0 + timedelta(hours=8))],
    )

    timeline = (await client.get(f"{URL}/{shipment.id}/events")).json()["data"]
    assert [(e["status"], e["mapped_status"]) for e in timeline["events"]] == [
        ("In Transit", "in_transit"),
        ("Picked Up", "picked_up"),
    ]
    assert (await client.get(f"{URL}/{uuid.uuid4()}/events")).status_code == 404

    couriers = (await client.get(f"{URL}/couriers")).json()["data"]["items"]
    assert [c["name"] for c in couriers] == ["Delhivery"]
    source = (await _get(client))["tracking_source"]
    assert source["status"] == "error" and source["last_failure_message"] == "token expired"


async def test_permission_and_authentication_are_enforced(
    db_session, client, make_authenticated_client
):
    assert (await client.get(URL)).status_code == 401
    no_ims = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="d6@x.com"
    )
    for path in (URL, f"{URL}/couriers", f"{URL}/{uuid.uuid4()}/events"):
        assert (await no_ims.get(path)).status_code == 403, path


async def test_endpoint_is_strictly_read_only(db_session, make_authenticated_client):
    client = await make_authenticated_client(db_session, permission_codes=READ, email="d7@x.com")
    order = await _order(db_session, "#R1", [("Z", "Z item", 4, None)])
    shipment = await _shipment(
        db_session, order, "AWB-R1", ShipmentStatus.DELIVERED, events=[("Delivered", T0)]
    )

    async def counts():
        return [
            await db_session.scalar(select(func.count()).select_from(m))
            for m in (ImsLedger, ImsBalance, InventoryMovement, ShipmentEvent, Shipment)
        ]

    before = await counts()
    await _get(client)
    await _get(client, "&status=delivered&q=R1")
    await client.get(f"{URL}/{shipment.id}/events")
    assert await counts() == before
