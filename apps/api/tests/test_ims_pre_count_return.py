"""RTO return of a parcel that left BEFORE the opening stock count: it was never
deducted and the count never held its goods, so the return is real extra stock
for warehouse 402 -- once, with the sale's SKUs and units, and only on proof."""

from __future__ import annotations

from datetime import timedelta

import pytest
from app.models.ims import ImsLedger
from app.services.ims_shipment_stock_service import ShipmentStockService, sweep
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import START, World, activate

pytestmark = pytest.mark.asyncio

OFD = "OUT FOR DELIVERY"
COUNT = START - timedelta(hours=1)  # the opening count, before the start


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100, other_stock=50)
    await w.approve("SKU-A", ("SKU-A", 3))
    return w


async def _credit(world: World, shipment_id, *, apply: bool) -> dict:
    out = await ShipmentStockService(world.db).credit_pre_count_return(
        shipment_id, COUNT, apply=apply
    )
    if apply:
        await world.db.commit()
    else:
        await world.db.rollback()
    return out


async def _early_return(world: World, quantity: int = 4, *, left_hour: float = -48):
    shipment_id, awb = await world.parcel(quantity=quantity)
    await world.travel(awb, "PICKED UP", OFD, first_hour=left_hour)
    await world.webhook(awb, "RTO DELIVERED", 30)
    return shipment_id, awb


async def test_a_return_of_a_parcel_that_left_before_the_count_adds_the_sale_once(world: World):
    shipment_id, awb = await _early_return(world)  # 4 x 3 = 12 units
    assert await world.status(shipment_id) == ("not_eligible", "dispatched_before_start")
    assert await world.balance("SKU-A") == 100  # never deducted

    preview = await _credit(world, shipment_id, apply=False)
    assert preview["result"] == "would_credit"
    assert [(p["sku"], p["units"]) for p in preview["products"]] == [("SKU-A", 12)]
    assert await world.balance("SKU-A") == 100  # a preview writes nothing

    done = await _credit(world, shipment_id, apply=True)
    assert done["result"] == "credited"
    assert await world.balance("SKU-A") == 112
    assert await world.balance("SKU-A", world.w251) == 50  # other warehouses untouched
    [movement] = await world.movements(shipment_id, "pre_count_return")
    assert (movement.quantity, movement.warehouse_id) == (12, world.w402)
    assert movement.original_movement_id is None
    [row] = (
        (
            await world.db.execute(
                select(ImsLedger).where(ImsLedger.shipment_movement_id == movement.id)
            )
        )
        .scalars()
        .all()
    )
    assert (row.quantity_delta, row.movement_type) == (12, "shipment_return_in")
    assert await world.status(shipment_id) == ("return_confirmed", "pre_count_return_credit")


async def test_repeating_it_a_sweep_or_another_rto_update_never_adds_twice(world: World):
    shipment_id, awb = await _early_return(world, quantity=2)  # 6 units
    await _credit(world, shipment_id, apply=True)
    again = await _credit(world, shipment_id, apply=True)
    assert again["result"] == "already_credited"
    await world.webhook(awb, "RTO DELIVERED", 31)
    await sweep(_TestSessionLocal)
    await ShipmentStockService(world.db).reconcile(shipment_id)
    assert await world.balance("SKU-A") == 106
    assert len(await world.movements(shipment_id, "pre_count_return")) == 1
    assert await world.status(shipment_id) == ("return_confirmed", "pre_count_return_credit")


async def test_a_parcel_that_left_after_the_count_is_held(world: World):
    shipment_id, _ = await _early_return(world, left_hour=-0.5)  # after COUNT (-1h)
    out = await _credit(world, shipment_id, apply=True)
    assert (out["result"], out["reason"]) == ("held", "left_after_count")
    assert await world.balance("SKU-A") == 100


async def test_a_parcel_with_no_proof_it_left_is_held(world: World):
    shipment_id, awb = await world.parcel(quantity=1)
    await world.webhook(awb, "RTO DELIVERED", 30)
    out = await _credit(world, shipment_id, apply=True)
    assert (out["result"], out["reason"]) == ("held", "no_proof_it_left_before_count")
    assert await world.balance("SKU-A") == 100


async def test_a_deducted_parcel_is_never_credited_this_way(world: World):
    shipment_id, awb = await world.parcel(quantity=1)
    await world.travel(awb, "PICKED UP", OFD)  # after the start: deducted
    assert await world.balance("SKU-A") == 97
    await world.webhook(awb, "RTO DELIVERED", 90)  # the normal automatic credit
    assert await world.balance("SKU-A") == 100
    out = await _credit(world, shipment_id, apply=True)
    assert (out["result"], out["reason"]) == ("held", "stock_already_moved")
    assert await world.balance("SKU-A") == 100  # not credited a second time


async def test_a_sku_without_an_approved_rule_is_held_not_guessed(world: World):
    await world.item("SKU-B", stock=10)
    shipment_id, awb = await world.parcel(sku="SKU-B", quantity=1)
    await world.travel(awb, "PICKED UP", OFD, first_hour=-48)
    await world.webhook(awb, "RTO DELIVERED", 30)
    out = await _credit(world, shipment_id, apply=True)
    assert (out["result"], out["reason"]) == ("held", "sku_not_approved")
    assert await world.balance("SKU-B") == 10
