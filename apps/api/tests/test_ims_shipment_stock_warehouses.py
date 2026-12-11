"""Courier stock moves in warehouse 402 only: a pickup deducts from it and a
confirmed sellable return credits it, whatever warehouse an older version
recorded as the supplier. If 402 or its stock record is missing, the movement
is held.

Also: the courier movements reconcile with the ledger and balances, a transfer
never changes total stock, and History keeps transfers out of Inward/Outward.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from app.core.exceptions import ConflictError, ValidationError
from app.models.ims import ImsBalance, ImsLedger
from app.models.ims_shipment_stock import ImsShipmentMovement
from app.models.inventory_architecture import Warehouse
from app.services.ims_service import IMSService
from app.services.ims_shipment_stock_service import ShipmentStockService, sweep
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import World, activate, hold_automatic_rto

pytestmark = pytest.mark.asyncio

OFD = "OUT FOR DELIVERY"


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)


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


# ------------------------------------------------ warehouse 402 only (deduction)
async def test_a_parcel_recorded_as_supplied_by_another_warehouse_still_deducts_from_402(
    world: World,
):
    shipment_id, awb = await world.parcel(quantity=1, warehouse_id=world.w251)  # 3 units
    await world.travel(awb, "PICKED UP", OFD)

    assert await world.balance("SKU-A", world.w402) == 97
    assert await world.balance("SKU-A", world.w251) == 50  # untouched
    [move] = await world.movements(shipment_id)
    assert move.warehouse_id == world.w402
    rows = (
        await world.db.execute(select(ImsLedger).where(ImsLedger.shipment_movement_id.is_not(None)))
    ).scalars().all()
    assert [(r.warehouse_id, r.quantity_delta, r.shipment_movement_id) for r in rows] == [
        (world.w402, -3, move.id)
    ]
    detail = await ShipmentStockService(world.db, await world.user()).detail(shipment_id)
    assert (detail["source_warehouse"]["code"], detail["source_warehouse"]["basis"]) == (
        "402", "warehouse_402")


async def test_an_unrecorded_parcel_also_deducts_from_402(world: World):
    shipment_id, awb = await world.parcel(quantity=1)
    await world.travel(awb, "PICKED UP", OFD)

    assert await world.balance("SKU-A", world.w402) == 97
    assert await world.balance("SKU-A", world.w251) == 50


async def test_missing_warehouse_402_holds_and_never_uses_the_recorded_warehouse(world: World):
    shipment_id, awb = await world.parcel(quantity=1, warehouse_id=world.w251)
    (await world.db.get(Warehouse, world.w402)).is_active = False
    await world.db.commit()

    await world.travel(awb, "PICKED UP", OFD)

    assert await world.status(shipment_id) == ("blocked", "warehouse_402_unavailable")
    assert await world.shipment_ledger_rows() == 0
    assert await world.balance("SKU-A", world.w251) == 50  # the other warehouse was not used
    assert await _totals(world) == (150, 150)

    # Once 402 is back, the retry worker deducts from it, once.
    (await world.db.get(Warehouse, world.w402)).is_active = True
    await world.db.commit()
    await sweep(_TestSessionLocal)
    assert await world.balance("SKU-A", world.w402) == 97
    assert await world.balance("SKU-A", world.w251) == 50


async def test_no_402_stock_record_holds_even_when_another_warehouse_has_plenty(world: World):
    await world.item("SKU-C", stock=0, other_stock=500)  # no balance row in 402 at all
    await world.approve("SKU-C", ("SKU-C", 1))
    shipment_id, awb = await world.parcel("SKU-C", 1, warehouse_id=world.w251)
    await world.travel(awb, "PICKED UP", OFD)

    assert await world.status(shipment_id) == ("blocked", "insufficient_stock")
    assert await world.balance("SKU-C", world.w251) == 500
    assert await world.shipment_ledger_rows() == 0


async def test_a_missing_sku_mapping_holds_and_moves_nothing_anywhere(world: World):
    await world.item("SKU-D", stock=10, other_stock=10)  # no approved conversion
    shipment_id, awb = await world.parcel("SKU-D", 1, warehouse_id=world.w251)
    await world.travel(awb, "PICKED UP", OFD)

    assert await world.status(shipment_id) == ("blocked", "sku_not_approved")
    assert (await world.balance("SKU-D", world.w402), await world.balance("SKU-D", world.w251)) == (
        10, 10)


async def test_the_api_refuses_any_warehouse_but_402(world: World):
    order_id, rows = await world.order(("SKU-A", 1))
    shipment_id, awb = await world.shipment(order_id)
    for other in (world.w251, uuid.uuid4()):
        with pytest.raises(ValidationError, match="warehouse 402"):
            await world.confirm(shipment_id, {rows["SKU-A"]: 1}, warehouse_id=other)
    state = await world.state(shipment_id)
    assert state is None or state.source_warehouse_id is None  # nothing recorded

    # Naming 402 itself is fine.
    await world.confirm(shipment_id, {rows["SKU-A"]: 1}, warehouse_id=world.w402)
    await world.travel(awb, "PICKED UP", OFD)
    assert await world.balance("SKU-A", world.w402) == 97
    await world.travel(awb, "RTO DELIVERED", first_hour=70)
    with pytest.raises(ValidationError, match="warehouse 402"):
        await _return(world, shipment_id, 3, warehouse_id=world.w251)
    assert await world.shipment_ledger_rows() == 1  # still only the deduction


# --------------------------------------------------- warehouse 402 only (return)
async def test_confirmed_rto_receipt_credits_402_only_and_links_back(world: World):
    shipment_id, awb = await world.parcel(quantity=2, warehouse_id=world.w251)  # 6 units
    await world.travel(awb, "PICKED UP", OFD)
    assert await world.balance("SKU-A", world.w402) == 94
    await world.travel(awb, "RTO INITIATED", "RTO IN TRANSIT", first_hour=60)
    assert await world.balance("SKU-A", world.w402) == 94  # no restoration yet

    await world.webhook(awb, "RTO DELIVERED", 70)
    assert await world.balance("SKU-A", world.w402) == 94  # courier status alone restores nothing
    await _return(world, shipment_id, 5, 1)  # 5 sellable, 1 damaged

    assert await world.balance("SKU-A", world.w402) == 99
    assert await world.balance("SKU-A", world.w251) == 50  # never touched
    [deduction] = await world.movements(shipment_id)
    [restoration] = await world.movements(shipment_id, "restoration")
    assert (restoration.warehouse_id, restoration.quantity) == (world.w402, 5)
    assert restoration.original_movement_id == deduction.id
    assert await _totals(world) == (150 - 6 + 5, 150 - 6 + 5)

    history = await ShipmentStockService(world.db).movement_history(shipment_id=shipment_id)
    by_type = {r["event_type"]: r for r in history["items"]}
    assert by_type["shipment_out"]["warehouse_code"] == "402"
    back = by_type["shipment_return_in"]
    assert back["warehouse_code"] == "402"
    assert back["original_movement_id"] == str(deduction.id)
    assert back["original_reference_no"] == by_type["shipment_out"]["reference_no"]
    assert back["awb"] == awb and back["order_number"] and back["skus"] == ["SKU-A"]


async def test_the_return_with_no_warehouse_named_goes_to_402_not_the_recorded_one(world: World):
    shipment_id, awb = await world.parcel(quantity=1, warehouse_id=world.w251)
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")

    await _return(world, shipment_id, 3)

    assert await world.balance("SKU-A", world.w402) == 100  # 100 - 3 + 3
    assert await world.balance("SKU-A", world.w251) == 50


async def test_a_missing_402_holds_the_receipt_and_a_second_receipt_is_refused(world: World):
    shipment_id, awb = await world.parcel(quantity=1)
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")
    warehouse = await world.db.get(Warehouse, world.w402)
    warehouse.is_active = False
    await world.db.commit()
    with pytest.raises(ConflictError, match="Warehouse 402 is missing or inactive"):
        await _return(world, shipment_id, 3)
    assert await world.shipment_ledger_rows() == 1  # only the deduction
    assert await world.balance("SKU-A", world.w251) == 50

    warehouse.is_active = True
    await world.db.commit()
    await _return(world, shipment_id, 2, 1)
    with pytest.raises(ConflictError, match="already been confirmed"):
        await _return(world, shipment_id, 3)  # not restored twice
    await world.webhook(awb, "RTO DELIVERED", 99)  # repeated courier update
    await world.webhook(awb, "PICKED UP", 98)  # repeated pickup, late
    await sweep(_TestSessionLocal)
    assert await world.shipment_ledger_rows() == 2
    assert await world.balance("SKU-A", world.w402) == 99  # 100 - 3 + 2
    assert await world.balance("SKU-A", world.w251) == 50


async def test_a_return_of_a_legacy_non_402_deduction_is_held_and_credits_nothing(world: World):
    """An earlier version could deduct from another warehouse. Such a return is
    never credited to 402 (that would invent stock there) nor to the other
    warehouse (the rule is 402 only): it is refused and held for a person."""
    shipment_id, awb = await world.parcel(quantity=1)
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")
    [move] = await world.movements(shipment_id)
    # Rewrite history the way an old version would have recorded it (raw SQL: the
    # ORM refuses to change a movement). Balances and ledger are left as they are.
    await world.db.execute(
        update(ImsShipmentMovement.__table__)
        .where(ImsShipmentMovement.__table__.c.id == move.id)
        .values(warehouse_id=world.w251)
    )
    await world.db.commit()
    world.db.expire_all()  # a real request starts from a fresh session
    before = (
        await world.balance("SKU-A", world.w402),
        await world.balance("SKU-A", world.w251),
        await _totals(world),
        await world.shipment_ledger_rows(),
    )

    for named in (None, world.w402):
        with pytest.raises(ConflictError, match="other than 402"):
            await _return(world, shipment_id, 3, warehouse_id=named)
    await sweep(_TestSessionLocal)  # the retry worker does not "fix" it either

    after = (
        await world.balance("SKU-A", world.w402),
        await world.balance("SKU-A", world.w251),
        await _totals(world),
        await world.shipment_ledger_rows(),
    )
    assert after == before  # no credit to either warehouse, no new ledger row
    assert await world.movements(shipment_id, "restoration") == []
    assert (await world.state(shipment_id)).return_confirmed_at is None  # still awaiting review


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
    await _return(world, second_id, 3, 1)  # partial: 3 sellable, 1 damaged
    assert await world.balance("SKU-B", world.w251) == 10  # the transfer only
    assert await world.balance("SKU-B", world.w402) == 23  # 24 - 4 + 3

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

    # The summary uses the India calendar; the machine clock may be UTC (a day behind
    # between 18:30 and midnight UTC).
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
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
