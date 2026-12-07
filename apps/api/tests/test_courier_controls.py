"""The three separate controls: tracking ingestion, OMS box inventory and IMS
warehouse 402 stock."""

from __future__ import annotations

import pytest
from app.core.config import Settings, settings
from app.core.exceptions import ConflictError
from app.models.enums import RTORestockStatus, RTOStatus
from app.models.ims_shipment_stock import ImsShipmentMovement
from app.models.inventory import InventoryMovement
from app.models.product import Product, ProductVariant
from app.models.rto import RTO
from app.models.shipment import ShipmentEvent
from app.services.rto_service import RTOService
from app.tasks import courier_recovery
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_ims_courier_automation_e2e import SHIP, _data, _post, _setup


def test_by_default_nothing_changes_stock() -> None:
    fields = Settings.model_fields
    assert fields["IMS_SHIPMENT_STOCK_ENABLED"].default is False
    assert fields["SHIPROCKET_TRACKING_SCHEDULE_ENABLED"].default is False
    assert fields["COURIER_TRACKING_INGESTION_ENABLED"].default is True
    assert fields["OMS_BOX_INVENTORY_AUTOMATION_ENABLED"].default is False


async def _variant(db: AsyncSession, sku: str):
    product = Product(title=f"P {sku}", source_system="manual")
    db.add(product)
    await db.flush()
    variant = ProductVariant(
        product_id=product.id, sku=sku, available_quantity=100, source_system="manual"
    )
    db.add(variant)
    await db.commit()
    return variant.id


async def _stock(db: AsyncSession, variant_id) -> int:
    return await db.scalar(
        select(ProductVariant.available_quantity)
        .where(ProductVariant.id == variant_id)
        .execution_options(populate_existing=True)
    )


async def _journey(db, make_client, monkeypatch, *, box: bool):
    world = await _setup(db, monkeypatch)
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_ENABLED", False)
    monkeypatch.setattr(settings, "OMS_BOX_INVENTORY_AUTOMATION_ENABLED", box)
    variant = await _variant(db, "SKU-BOX")
    order_id, _ = await world.order(("SKU-BOX", 5))
    _, awb = await world.shipment(order_id)
    client = await make_client(db, permission_codes=["ims.read"])
    for hours, status in ((24, "PICKED UP"), (30, "OUT FOR DELIVERY"), (60, "RTO DELIVERED")):
        await _post(client, awb, status, hours)
    return client, variant


async def test_tracking_only_stores_events_and_changes_no_stock_at_all(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    client, variant = await _journey(db_session, make_authenticated_client, monkeypatch, box=False)

    async def count(model):
        return await db_session.scalar(select(func.count()).select_from(model))

    assert await count(ShipmentEvent) == 3
    assert await _stock(db_session, variant) == 100
    assert await count(InventoryMovement) == 0
    assert await count(ImsShipmentMovement) == 0
    assert await count(RTO) == 0
    controls = (await _data(await client.get(f"{SHIP}/status")))["controls"]
    assert controls == {
        "courier_tracking_ingestion": True,
        "oms_box_inventory": False,
        "warehouse_402_stock": False,
    }
    data = await _data(await client.get(f"{SHIP}/activity"))
    assert len(data["courier_events"]) == 3


async def test_box_inventory_still_works_when_switched_on(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    _, variant = await _journey(db_session, make_authenticated_client, monkeypatch, box=True)
    assert await _stock(db_session, variant) < 100
    assert await db_session.scalar(select(func.count()).select_from(ImsShipmentMovement)) == 0


async def test_with_box_automation_off_a_return_cannot_restock_what_never_left(
    db_session: AsyncSession, monkeypatch
) -> None:
    from tests.ims_shipment_stock_helpers import World

    world = await World(db_session).setup()
    variant = await _variant(db_session, "SKU-BOX")
    order_id, _ = await world.order(("SKU-BOX", 5))
    shipment_id, _ = await world.shipment(order_id)
    rto = RTO(
        shipment_id=shipment_id,
        order_id=order_id,
        status=RTOStatus.RECEIVED,
        restock_status=RTORestockStatus.AWAITING_VERIFICATION,
        source_system="shiprocket",
    )
    db_session.add(rto)
    await db_session.commit()
    monkeypatch.setattr(settings, "OMS_BOX_INVENTORY_AUTOMATION_ENABLED", False)
    with pytest.raises(ConflictError):
        await RTOService(db_session).verify_warehouse_receipt(rto.id, actor=await world.user())
    assert await _stock(db_session, variant) == 100


def test_the_scheduled_refresh_does_nothing_unless_switched_on(monkeypatch) -> None:
    monkeypatch.setattr(settings, "SHOPIFY_LIVE_MODE", False)
    assert not courier_recovery.tracking_schedule_allowed()

    def never(*args, **kwargs):
        raise AssertionError("must not touch anything")

    monkeypatch.setattr(courier_recovery.asyncio, "run", never)
    courier_recovery.scheduled_tracking_task()
    monkeypatch.setattr(settings, "SHIPROCKET_TRACKING_SCHEDULE_ENABLED", True)
    assert courier_recovery.tracking_schedule_allowed()
    monkeypatch.setattr(settings, "COURIER_TRACKING_INGESTION_ENABLED", False)
    assert not courier_recovery.tracking_schedule_allowed()
