"""Tracking-only operation (the default): courier tracking from every ingestion
path, for every status, leaves every stock, reservation and return table exactly
as it was."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid

from app.core.config import Settings, settings
from app.db.base import Base
from app.integrations.shiprocket.normalizer import TRACKING_NORMALIZER
from app.integrations.shiprocket.sync import apply_tracking_event
from app.models.integration import Integration, IntegrationCode, IntegrationType
from app.models.order_reservation import OrderInventoryReservation
from app.models.product import Product, ProductVariant
from app.models.shipment import Shipment, ShipmentEvent
from app.services import courier_recovery_service as recovery
from app.services.inventory_service import InventoryService
from app.services.rto_service import RTOService
from app.services.shipment_service import ShipmentService
from app.services.shiprocket_service import ShiprocketOperationsService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.ims_shipment_stock_helpers import World, courier_time
from tests.test_ims_courier_automation_e2e import HOOK, SECRET

# Written by tracking itself, so allowed to change. Everything else whose name
# touches stock, reservations or returns must not.
_STOCK_WORDS = ("inventory", "stock", "ims_", "reserv", "rto", "variant", "movement")
_JOURNEY = (
    "PICKUP SCHEDULED",
    "PICKED UP",
    "IN TRANSIT",
    "OUT FOR DELIVERY",
    "UNDELIVERED",
    "DELIVERED",
    "RTO INITIATED",
    "RTO IN TRANSIT",
    "RTO DELIVERED",
    "CANCELLED",
)
_SECRET_NP = "tracking-only-nimbus"


async def _picture(db: AsyncSession) -> dict[str, list]:
    picture = {}
    for table in Base.metadata.sorted_tables:
        if any(word in table.name for word in _STOCK_WORDS):
            rows = (await db.execute(select(table))).all()
            picture[table.name] = sorted(repr(tuple(r)) for r in rows)
    return picture


async def _setup(db: AsyncSession, monkeypatch) -> World:
    # The application defaults, exactly as a deployment without these settings.
    for name in (
        "OMS_BOX_INVENTORY_AUTOMATION_ENABLED",
        "IMS_SHIPMENT_STOCK_ENABLED",
        "COURIER_TRACKING_INGESTION_ENABLED",
        "SHOPIFY_LIVE_MODE",
    ):
        monkeypatch.setattr(settings, name, Settings.model_fields[name].default)
    monkeypatch.setattr(settings, "SHIPROCKET_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(settings, "NIMBUSPOST_WEBHOOK_SECRET", _SECRET_NP)
    for code, name in (
        (IntegrationCode.SHIPROCKET, "Shiprocket"),
        (IntegrationCode.NIMBUSPOST, "NimbusPost"),
    ):
        db.add(Integration(code=code, name=name, type=IntegrationType.COURIER, enabled=True))
    await db.commit()
    world = await World(db).setup()
    await world.item("SKU-T", stock=50, other_stock=20)
    await world.approve("SKU-T", ("SKU-T", 1))
    product = Product(title="Tracked", source_system="manual")
    db.add(product)
    await db.flush()
    db.add(
        ProductVariant(
            product_id=product.id, sku="SKU-T", available_quantity=100, source_system="manual"
        )
    )
    await db.commit()
    return world


async def _parcel(world: World, db: AsyncSession) -> tuple[uuid.UUID, uuid.UUID, str]:
    """An order with a reservation and confirmed contents: everything a
    stock-changing path would need."""
    order_id, rows = await world.order(("SKU-T", 4))
    shipment_id, awb = await world.shipment(order_id)
    await world.confirm(shipment_id, {rows["SKU-T"]: 4})
    variant = await db.scalar(select(ProductVariant.id).where(ProductVariant.sku == "SKU-T"))
    db.add(OrderInventoryReservation(order_id=order_id, product_variant_id=variant, quantity=1))
    await db.commit()
    return order_id, shipment_id, awb


async def test_shiprocket_webhooks_repeats_and_recovery_change_no_stock(
    db_session: AsyncSession, client, monkeypatch
) -> None:
    world = await _setup(db_session, monkeypatch)
    _, _, awb = await _parcel(world, db_session)
    before = await _picture(db_session)
    assert before["ims_ledger"] and before["product_variants"]
    assert before["order_inventory_reservations"]
    for _ in range(2):  # the second round is every delivery repeated
        for hours, status in enumerate(_JOURNEY, start=24):
            body = {"awb": awb, "current_status": status, "current_timestamp": courier_time(hours)}
            response = await client.post(HOOK, json=body, headers={"X-Api-Key": SECRET})
            assert response.status_code == 200, response.text
    await recovery.recover_stale(async_sessionmaker(bind=db_session.bind, expire_on_commit=False))
    assert await db_session.scalar(select(func.count()).select_from(ShipmentEvent)) == len(_JOURNEY)
    assert await _picture(db_session) == before


async def test_a_polled_and_a_manual_refresh_change_no_stock(
    db_session: AsyncSession, monkeypatch
) -> None:
    world = await _setup(db_session, monkeypatch)
    _, shipment_id, _ = await _parcel(world, db_session)
    before = await _picture(db_session)
    scans = [
        {"date": courier_time(h), "status": "X", "sr-status-label": label}
        for h, label in enumerate(_JOURNEY, start=24)
    ]
    for scan in scans:  # scheduled / bulk refresh path
        await apply_tracking_event(
            db_session,
            await db_session.get(Shipment, shipment_id),
            TRACKING_NORMALIZER.normalize_event(scan),
            shipment_service=ShipmentService(db_session),
            rto_service=RTOService(db_session),
            inventory_service=InventoryService(db_session),
        )

    class Adapter:  # no network: the manual "Refresh Tracking" button
        async def get_tracking(self, awb):
            later = [dict(s, date=courier_time(100 + i)) for i, s in enumerate(scans)]
            return {"tracking_data": {"shipment_track_activities": later}}

    monkeypatch.setattr(ShiprocketOperationsService, "_get_adapter", lambda self: Adapter())
    await ShiprocketOperationsService(db_session).refresh_tracking_for_shipment(
        shipment_id, actor=None
    )
    assert await db_session.scalar(select(func.count()).select_from(ShipmentEvent)) >= 20
    assert await _picture(db_session) == before


async def test_nimbuspost_webhooks_change_no_stock(
    db_session: AsyncSession, client, monkeypatch
) -> None:
    world = await _setup(db_session, monkeypatch)
    order_id, rows = await world.order(("SKU-T", 4))
    shipment = Shipment(
        order_id=order_id, awb="NPTRACK1", source_system="nimbuspost", external_id="NPTRACK1"
    )
    db_session.add(shipment)
    await db_session.commit()
    await world.confirm(shipment.id, {rows["SKU-T"]: 4})
    before = await _picture(db_session)

    async def send(event: str, payload: dict, delivery: str) -> None:
        raw = json.dumps(payload).encode()
        signature = "sha256=" + hmac.new(_SECRET_NP.encode(), raw, hashlib.sha256).hexdigest()
        response = await client.post(
            "/api/v1/webhooks/couriers/nimbuspost",
            content=raw,
            headers={
                "x-nimbus-signature": signature,
                "x-nimbus-event": event,
                "x-nimbus-delivery": delivery,
                "content-type": "application/json",
            },
        )
        assert response.status_code == 200, response.text

    codes = ("PP", "IT", "OFD", "EX", "DL", "RT", "RT-IT", "RT-DL")
    for index, code in enumerate(codes):
        await send(
            "tracking.updated",
            {
                "awb_number": "NPTRACK1",
                "status_code": code,
                "status": code,
                "event_time": f"2026-12-0{1 + index % 4}T0{index}:00:00Z",
            },
            f"d-{index}",
        )
    await send("order.updated", {"awb_number": "NPTRACK1", "status": "cancelled"}, "d-cancel")
    assert await db_session.scalar(select(func.count()).select_from(ShipmentEvent)) >= len(codes) - 1
    assert await _picture(db_session) == before


async def test_live_mode_tracking_changes_no_stock(
    db_session: AsyncSession, client, monkeypatch
) -> None:
    world = await _setup(db_session, monkeypatch)
    _, _, awb = await _parcel(world, db_session)
    before = await _picture(db_session)
    monkeypatch.setattr(settings, "SHOPIFY_LIVE_MODE", True)
    body = {"awb": awb, "current_status": "OUT FOR DELIVERY", "current_timestamp": courier_time(30)}
    response = await client.post(HOOK, json=body, headers={"X-Api-Key": SECRET})
    assert response.status_code == 200
    assert await _picture(db_session) == before
