"""Automatic RTO credit: the courier's RTO Delivered returns what was deducted
for that AWB to Warehouse 402, once, with no staff receipt. Anything doubtful
is held. Tracking goes through the real Shiprocket webhook service."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.models.commerce_snapshot import CommerceOrderSnapshot
from app.models.ims import ImsLedger
from app.models.order import Order
from app.models.shipment import Shipment
from app.services.ims_shipment_stock_service import (
    ShipmentStockService,
    automatic_return_lines,
    sweep,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import World, activate

pytestmark = pytest.mark.asyncio

OFD = "OUT FOR DELIVERY"


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100, other_stock=50)
    await w.approve("SKU-A", ("SKU-A", 3))
    return w


async def _ledger(w: World, shipment_id, kind: str) -> list[ImsLedger]:
    rows = await w.movements(shipment_id, kind)
    ids = [m.id for m in rows]
    return list(
        (
            await w.db.execute(select(ImsLedger).where(ImsLedger.shipment_movement_id.in_(ids)))
        ).scalars()
    )


async def test_rto_delivered_credits_the_deducted_units_to_402_without_staff(world: World):
    shipment_id, awb = await world.parcel(quantity=4)  # 12 units
    await world.travel(awb, "PICKED UP", OFD)
    assert await world.balance("SKU-A") == 88

    await world.travel(awb, "RTO INITIATED", "RTO IN TRANSIT")
    assert await world.balance("SKU-A") == 88  # in transit back: nothing yet

    await world.webhook(awb, "RTO DELIVERED", 90)

    assert await world.status(shipment_id) == ("return_confirmed", "auto_rto_credit")
    assert await world.balance("SKU-A") == 100
    assert await world.balance("SKU-A", world.w251) == 50
    [restoration] = await world.movements(shipment_id, "restoration")
    [deduction] = await world.movements(shipment_id)
    assert (restoration.quantity, restoration.warehouse_id) == (12, world.w402)
    assert restoration.original_movement_id == deduction.id
    assert restoration.actor_user_id is None  # nobody confirmed it: the courier status did
    [row] = await _ledger(world, shipment_id, "restoration")
    assert (row.warehouse_id, row.quantity_delta, row.movement_type) == (
        world.w402,
        12,
        "shipment_return_in",
    )
    state = await world.state(shipment_id)
    assert state.return_confirmed_by is None and state.return_confirmed_at is not None


async def test_repeated_webhooks_refreshes_and_sweeps_credit_once(world: World):
    shipment_id, awb = await world.parcel(quantity=2)  # 6 units
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")
    for hours in (91, 92, 93):
        await world.webhook(awb, "RTO DELIVERED", hours)
    await sweep(_TestSessionLocal)
    await sweep(_TestSessionLocal)
    await ShipmentStockService(world.db).reconcile(shipment_id)

    assert await world.balance("SKU-A") == 100
    assert len(await world.movements(shipment_id, "restoration")) == 1
    assert await world.shipment_ledger_rows() == 2  # one out, one back
    assert await world.status(shipment_id) == ("return_confirmed", "auto_rto_credit")


async def test_a_late_return_after_the_courier_moved_on_still_credits_only_the_deduction(
    world: World,
):
    """Credit never exceeds the deduction, even for a returned parcel that
    later shows other statuses or is re-reported."""
    shipment_id, awb = await world.parcel(quantity=1)  # 3 units
    await world.travel(awb, "PICKED UP", "RTO DELIVERED")
    await world.webhook(awb, "DELIVERED", 99)
    await sweep(_TestSessionLocal)
    [deduction] = await world.movements(shipment_id)
    [restoration] = await world.movements(shipment_id, "restoration")
    assert restoration.quantity <= deduction.quantity == 3
    assert await world.balance("SKU-A") == 100


async def test_a_partial_return_credits_only_the_returned_awb(world: World):
    """Two parcels of one order, contents confirmed per AWB: when one comes
    back, only its own units return; the other parcel's deduction stands."""
    order_id, rows = await world.order(("SKU-A", 5))
    first, awb1 = await world.shipment(order_id)
    second, awb2 = await world.shipment(order_id)
    await world.confirm(first, {rows["SKU-A"]: 2})  # 6 units
    await world.confirm(second, {rows["SKU-A"]: 3})  # 9 units
    await world.travel(awb1, "PICKED UP", OFD)
    await world.travel(awb2, "PICKED UP", OFD)
    assert await world.balance("SKU-A") == 100 - 15

    await world.travel(awb1, "RTO INITIATED", "RTO DELIVERED", first_hour=60)

    assert await world.balance("SKU-A") == 100 - 9
    assert await world.status(first) == ("return_confirmed", "auto_rto_credit")
    assert await world.status(second) == ("deducted", None)
    assert await world.movements(second, "restoration") == []
    [restoration] = await world.movements(first, "restoration")
    assert restoration.quantity == 6


async def test_a_return_with_no_original_deduction_credits_nothing(world: World):
    shipment_id, awb = await world.parcel()
    await world.webhook(awb, "RTO DELIVERED", 90)
    assert await world.status(shipment_id) == ("needs_review", "returned_without_deduction")
    assert await world.balance("SKU-A") == 100
    assert await world.movements(shipment_id, "restoration") == []
    assert await world.shipment_ledger_rows() == 0


async def test_a_parcel_returned_that_was_never_picked_up_after_the_start_credits_nothing(
    world: World,
):
    """No historical RTO credits: the parcel was picked up before the boundary,
    so it was never deducted and its return adds nothing."""
    shipment_id, awb = await world.parcel(quantity=2)
    await world.webhook(awb, "PICKED UP", -48)  # before the start
    await world.webhook(awb, "RTO DELIVERED", 90)
    assert await world.balance("SKU-A") == 100
    assert await world.movements(shipment_id) == []
    assert await world.movements(shipment_id, "restoration") == []
    assert await world.shipment_ledger_rows() == 0


async def test_an_order_whose_contents_were_not_confirmed_per_parcel_is_held(world: World):
    """Contents came from the OMS order, then the order gained a second AWB:
    this parcel's share is not provable, so the credit waits for review."""
    shipment_id, awb = await world.parcel(quantity=2, confirm=False)
    await world.travel(awb, "PICKED UP", OFD)
    assert await world.balance("SKU-A") == 94  # taken from the single-parcel order
    shipment = await world.db.get(Shipment, shipment_id)
    await world.shipment(shipment.order_id)  # a second AWB appears on the order

    await world.webhook(awb, "RTO DELIVERED", 90)

    assert await world.status(shipment_id) == (
        "awaiting_return_verification",
        "rto_multi_parcel_order",
    )
    assert await world.balance("SKU-A") == 94
    assert await world.movements(shipment_id, "restoration") == []


async def test_shopify_showing_more_parcels_blocks_contents_taken_from_the_order(world: World):
    """The OMS holds one AWB but Shopify lists a second tracking number for the
    order: the whole order is never deducted against this AWB."""
    order_id, rows = await world.order(("SKU-A", 4))
    shipment_id, awb = await world.shipment(order_id)
    order = await world.db.get(Order, order_id)
    world.db.add(
        CommerceOrderSnapshot(
            provider="shopify",
            external_order_id="ext-1",
            order_number=order.order_number.lstrip("#"),
            fetched_at=datetime.now(UTC),
            lines=[],
            fulfillments=[
                {"status": "SUCCESS", "tracking": [awb], "lines": []},
                {"status": "SUCCESS", "tracking": ["OTHER-AWB-1"], "lines": []},
            ],
        )
    )
    await world.db.commit()

    await world.travel(awb, "PICKED UP", OFD)

    assert await world.balance("SKU-A") == 100  # held for review, nothing deducted
    state = await world.state(shipment_id)
    assert state.status in ("needs_review", "blocked")
    assert await world.movements(shipment_id) == []


async def test_a_missing_402_holds_the_credit_and_touches_no_other_warehouse(world: World):
    from app.models.inventory_architecture import Warehouse

    shipment_id, awb = await world.parcel(quantity=1)
    await world.travel(awb, "PICKED UP", OFD)
    warehouse = await world.db.get(Warehouse, world.w402)
    warehouse.is_active = False
    await world.db.commit()

    await world.webhook(awb, "RTO DELIVERED", 90)

    assert (await world.status(shipment_id))[0] == "awaiting_return_verification"
    assert await world.movements(shipment_id, "restoration") == []
    assert await world.balance("SKU-A", world.w251) == 50


async def test_automatic_credits_are_listed_for_reports_and_audited(world: World):
    shipment_id, awb = await world.parcel(quantity=1)
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")

    found = await automatic_return_lines(world.db, warehouse_id=world.w402)
    assert [(line.sellable_quantity, line.damaged_quantity) for line, _ in found] == [(3, 0)]
    assert await automatic_return_lines(world.db, warehouse_id=world.w251) == []
    # A second pass over the same data lists it again but never adds rows.
    assert (
        await world.db.scalar(
            select(func.count())
            .select_from(ImsLedger)
            .where(ImsLedger.movement_type == "shipment_return_in")
        )
        == 1
    )


# ---------------------------------------------------------------- NimbusPost
async def test_nimbuspost_rto_delivered_credits_the_deduction_once_with_no_staff(
    world: World,
):
    from tests.test_ims_shipment_stock_nimbuspost import nimbus_parcel, send, travel

    shipment_id, awb, _ = await nimbus_parcel(world, ("SKU-A", 4))  # 12 units
    await travel(world, awb, "PKD", "OFD")
    assert await world.balance("SKU-A") == 88
    for hours, code in enumerate(("RT", "RT-IT", "RT-OFD", "RT-UD"), start=60):
        await send(world.db, awb, code, hours)  # return journey: nothing yet
        assert await world.balance("SKU-A") == 88, code

    await send(world.db, awb, "RT-DL", 90)

    assert await world.status(shipment_id) == ("return_confirmed", "auto_rto_credit")
    assert await world.balance("SKU-A") == 100
    [restoration] = await world.movements(shipment_id, "restoration")
    assert (restoration.quantity, restoration.warehouse_id) == (12, world.w402)
    assert restoration.actor_user_id is None
    assert await world.balance("SKU-A", world.w251) == 50

    for hours in (91, 92):  # repeated RT-DL, retries and sweeps
        await send(world.db, awb, "RT-DL", hours)
    await sweep(_TestSessionLocal)
    await sweep(_TestSessionLocal)
    assert await world.balance("SKU-A") == 100
    assert len(await world.movements(shipment_id, "restoration")) == 1
    assert await world.shipment_ledger_rows() == 2


async def test_nimbuspost_return_without_a_deduction_credits_nothing(world: World):
    from tests.test_ims_shipment_stock_nimbuspost import nimbus_parcel, send

    shipment_id, awb, _ = await nimbus_parcel(world, ("SKU-A", 2))
    await send(world.db, awb, "RT-DL", 90)  # never picked up, never deducted
    assert await world.balance("SKU-A") == 100
    assert await world.movements(shipment_id) == []
    assert await world.movements(shipment_id, "restoration") == []
    assert await world.shipment_ledger_rows() == 0


async def test_nimbuspost_split_order_returns_only_the_returned_parcels_units(world: World):
    from app.models.shipment import Shipment

    from tests.test_ims_shipment_stock_nimbuspost import send, travel

    order_id, rows = await world.order(("SKU-A", 5))
    awbs = []
    for quantity in (2, 3):
        awb = f"NP{order_id.hex[:6].upper()}{quantity}"
        shipment = Shipment(order_id=order_id, awb=awb, source_system="nimbuspost", external_id=awb)
        world.db.add(shipment)
        await world.db.commit()
        await world.confirm(shipment.id, {rows["SKU-A"]: quantity})
        awbs.append((shipment.id, awb))
    for _, awb in awbs:
        await travel(world, awb, "PKD", "OFD")
    assert await world.balance("SKU-A") == 100 - 15

    await send(world.db, awbs[0][1], "RT-DL", 90)

    assert await world.balance("SKU-A") == 100 - 9  # only the first parcel's 6 units
    assert await world.status(awbs[1][0]) == ("deducted", None)
