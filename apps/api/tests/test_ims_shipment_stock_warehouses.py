"""Courier stock follows the warehouse that supplied the parcel, and a return
goes back into the warehouse that physically received it.

Also: the courier movements reconcile with the ledger and balances, a transfer
never changes total stock, and History keeps transfers out of Inward/Outward.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from app.core.exceptions import ConflictError, ValidationError
from app.models.ims import ImsBalance, ImsLedger
from app.models.inventory_architecture import Warehouse
from app.services.ims_service import IMSService
from app.services.ims_shipment_stock_service import ShipmentStockService, sweep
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
    await w.item("SKU-A", stock=100, other_stock=50)  # 402: 100, 251: 50
    await w.approve("SKU-A", ("SKU-A", 3))  # 1 sold = 3 units
    return w


async def _return(w: World, shipment_id, sellable: int, damaged: int = 0, warehouse_id=None):
    [move] = await w.movements(shipment_id)
    return await ShipmentStockService(w.db, await w.user()).confirm_return(
        shipment_id,
        [{"movement_id": move.id, "sellable_quantity": sellable, "damaged_quantity": damaged}],
        None,
        warehouse_id=warehouse_id,
    )


async def _totals(w: World) -> tuple[int, int]:
    """(sum of balances, sum of ledger deltas): they must always agree."""
    balances = await w.db.scalar(select(func.coalesce(func.sum(ImsBalance.quantity), 0)))
    ledger = await w.db.scalar(select(func.coalesce(func.sum(ImsLedger.quantity_delta), 0)))
    return int(balances), int(ledger)


# --------------------------------------------------- the supplying warehouse
async def test_deduction_comes_out_of_the_warehouse_that_supplied_the_parcel(world: World):
    shipment_id, awb = await world.parcel(quantity=1, warehouse_id=world.w251)  # 3 units
    await world.travel(awb, "PICKED UP", OFD)

    assert await world.balance("SKU-A", world.w251) == 47
    assert await world.balance("SKU-A", world.w402) == 100  # not assumed to be 402
    [move] = await world.movements(shipment_id)
    assert move.warehouse_id == world.w251
    row = (
        await world.db.execute(select(ImsLedger).where(ImsLedger.movement_type == "shipment_out"))
    ).scalar_one()
    assert (row.warehouse_id, row.quantity_delta, row.shipment_movement_id) == (
        world.w251, -3, move.id)
    detail = await ShipmentStockService(world.db, await world.user()).detail(shipment_id)
    assert detail["source_warehouse"]["code"] == "251"
    assert detail["source_warehouse"]["basis"] == "recorded"


async def test_an_unrecorded_parcel_keeps_the_earlier_402_behaviour(world: World):
    shipment_id, awb = await world.parcel(quantity=1)
    await world.travel(awb, "PICKED UP", OFD)

    assert await world.balance("SKU-A", world.w402) == 97
    assert await world.balance("SKU-A", world.w251) == 50
    detail = await ShipmentStockService(world.db, await world.user()).detail(shipment_id)
    assert (detail["source_warehouse"]["code"], detail["source_warehouse"]["basis"]) == (
        "402", "default_402")


async def test_a_deactivated_supplying_warehouse_blocks_and_moves_nothing(world: World):
    shipment_id, awb = await world.parcel(quantity=1, warehouse_id=world.w251)
    (await world.db.get(Warehouse, world.w251)).is_active = False
    await world.db.commit()

    await world.travel(awb, "PICKED UP", OFD)

    assert await world.status(shipment_id) == ("blocked", "source_warehouse_unavailable")
    assert await world.shipment_ledger_rows() == 0
    assert await _totals(world) == (150, 150)


async def test_the_warehouse_must_be_an_active_ims_warehouse_and_is_locked_after_deduction(
    world: World,
):
    order_id, rows = await world.order(("SKU-A", 1))
    shipment_id, awb = await world.shipment(order_id)
    with pytest.raises(ValidationError, match="active IMS warehouse"):
        await world.confirm(shipment_id, {rows["SKU-A"]: 1}, warehouse_id=uuid.uuid4())

    await world.confirm(shipment_id, {rows["SKU-A"]: 1}, warehouse_id=world.w251)
    await world.travel(awb, "PICKED UP", OFD)
    with pytest.raises(ConflictError, match="already been deducted"):
        await world.confirm(shipment_id, {rows["SKU-A"]: 1}, warehouse_id=world.w402)
    assert (await world.state(shipment_id)).source_warehouse_id == world.w251


# ----------------------------------------------------- the receiving warehouse
async def test_rto_received_at_a_different_warehouse_restores_there_and_links_back(
    world: World,
):
    shipment_id, awb = await world.parcel(quantity=2)  # 6 units out of 402
    await world.travel(awb, "PICKED UP", OFD)
    assert await world.balance("SKU-A", world.w402) == 94
    await world.travel(awb, "RTO INITIATED", "RTO IN TRANSIT", first_hour=60)
    assert await world.balance("SKU-A", world.w251) == 50  # no restoration yet

    await world.webhook(awb, "RTO DELIVERED", 70)
    await _return(world, shipment_id, 5, 1, warehouse_id=world.w251)

    assert await world.balance("SKU-A", world.w402) == 94  # still short by what left
    assert await world.balance("SKU-A", world.w251) == 55  # received there
    [deduction] = await world.movements(shipment_id)
    [restoration] = await world.movements(shipment_id, "restoration")
    assert (restoration.warehouse_id, restoration.quantity) == (world.w251, 5)
    assert restoration.original_movement_id == deduction.id
    assert await _totals(world) == (150 - 6 + 5, 150 - 6 + 5)

    history = await ShipmentStockService(world.db).movement_history(shipment_id=shipment_id)
    by_type = {r["event_type"]: r for r in history["items"]}
    assert by_type["shipment_out"]["warehouse_code"] == "402"
    back = by_type["shipment_return_in"]
    assert back["warehouse_code"] == "251"
    assert back["original_movement_id"] == str(deduction.id)
    assert back["original_reference_no"] == by_type["shipment_out"]["reference_no"]
    assert back["awb"] == awb and back["order_number"] and back["skus"] == ["SKU-A"]


async def test_the_return_defaults_to_the_supplying_warehouse_not_402(world: World):
    shipment_id, awb = await world.parcel(quantity=1, warehouse_id=world.w251)
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")

    await _return(world, shipment_id, 3)

    assert await world.balance("SKU-A", world.w251) == 50  # 50 - 3 + 3
    assert await world.balance("SKU-A", world.w402) == 100


async def test_an_inactive_receiving_warehouse_is_refused_and_a_second_receipt_too(
    world: World,
):
    shipment_id, awb = await world.parcel(quantity=1)
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")
    with pytest.raises(ConflictError, match="missing or inactive"):
        await _return(world, shipment_id, 3, warehouse_id=uuid.uuid4())
    assert await world.shipment_ledger_rows() == 1  # only the deduction

    await _return(world, shipment_id, 2, 1, warehouse_id=world.w251)
    with pytest.raises(ConflictError, match="already been confirmed"):
        await _return(world, shipment_id, 3, warehouse_id=world.w402)  # not restored twice
    await world.webhook(awb, "RTO DELIVERED", 99)  # repeated courier update
    await sweep(_TestSessionLocal)
    assert await world.shipment_ledger_rows() == 2
    assert await world.balance("SKU-A", world.w251) == 52


# ------------------------------------------- reconciliation and transfers
async def test_courier_movements_transfers_and_pack_conversion_reconcile(world: World):
    await world.item("SKU-B", stock=40)
    await world.approve("SKU-B", ("SKU-B", 2))  # 1 sold = 2 units
    ims = IMSService(world.db, await world.user())

    shipment_id, awb = await world.parcel("SKU-B", 3)  # 3 sold x 2 = 6 units
    await world.travel(awb, "PICKED UP", OFD, "DELIVERED")  # delivered: no 2nd movement
    assert await world.balance("SKU-B", world.w402) == 34
    assert await world.shipment_ledger_rows() == 1

    await ims.transfer({
        "idempotency_key": uuid.uuid4().hex, "source_warehouse_id": world.w402,
        "destination_warehouse_id": world.w251,
        "lines": [{"item_id": world.items["SKU-B"], "quantity": 10}],
    })
    after_transfer = await _totals(world)
    assert await world.balance("SKU-B", world.w402) == 24
    assert await world.balance("SKU-B", world.w251) == 10
    assert after_transfer[0] == after_transfer[1] == 100 + 50 + 40 - 6  # a transfer adds nothing

    second_id, second_awb = await world.parcel("SKU-B", 2, warehouse_id=world.w251)  # 4 units
    await world.travel(second_awb, "PICKED UP", OFD, "RTO DELIVERED")
    await _return(world, second_id, 3, 1, warehouse_id=world.w402)  # partial, elsewhere
    assert await world.balance("SKU-B", world.w251) == 6
    assert await world.balance("SKU-B", world.w402) == 27

    balances, ledger = await _totals(world)
    assert balances == ledger == 100 + 50 + 40 - 6 - 4 + 3
    per_cell = (
        await world.db.execute(
            select(ImsLedger.warehouse_id, ImsLedger.item_id, func.sum(ImsLedger.quantity_delta))
            .group_by(ImsLedger.warehouse_id, ImsLedger.item_id)
        )
    ).all()
    for warehouse_id, item_id, total in per_cell:
        stored = await world.db.scalar(
            select(ImsBalance.quantity).where(
                ImsBalance.warehouse_id == warehouse_id, ImsBalance.item_id == item_id
            )
        )
        assert int(stored) == int(total)


async def test_history_keeps_transfers_apart_from_inward_and_outward(world: World):
    ims = IMSService(world.db, await world.user())
    await ims.transfer({
        "idempotency_key": uuid.uuid4().hex, "source_warehouse_id": world.w402,
        "destination_warehouse_id": world.w251,
        "lines": [{"item_id": world.items["SKU-A"], "quantity": 30}],
    })
    shipment_id, awb = await world.parcel(quantity=1)  # 3 units leave 402
    await world.travel(awb, "PICKED UP", OFD)

    today = date.today()
    summary = await ims.warehouse_date_summary(date_from=today, date_to=today)
    rows = {r["warehouse"]["code"]: r for r in summary["warehouses"]}
    # Stock-in and the courier deduction are Inward/Outward; the transfer is not.
    assert (rows["402"]["inward"], rows["402"]["outward"]) == (100, 3)
    assert (rows["402"]["transfer_in"], rows["402"]["transfer_out"]) == (0, 30)
    assert rows["402"]["closing"] == 67
    assert (rows["251"]["inward"], rows["251"]["transfer_in"]) == (50, 30)
    assert rows["251"]["closing"] == 80
    total = summary["all_warehouses"]
    assert (total["inward"], total["outward"]) == (150, 3)
    assert (total["transfer_in"], total["transfer_out"]) == (30, 30)
    assert total["closing"] == 147  # 150 in, 3 out; the transfer changed nothing
    assert total["closing"] == total["opening"] + total["inward"] - total["outward"]
