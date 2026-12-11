"""Warehouse 402 shipment stock: deduction, returns, safety rules and the API.

Tracking is delivered through the real `ShiprocketWebhookService`, so these
also cover the hook and show the existing OMS RTO workflow still runs.
Row-lock concurrency is in `test_ims_shipment_stock_postgres.py`.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from app.core.config import settings
from app.core.exceptions import ConflictError, ValidationError
from app.integrations.shiprocket.sync import refresh_tracking
from app.models.enums import RTORestockStatus, ShipmentStatus, SyncType
from app.models.ims import ImsLedger
from app.models.ims_shipment_stock import ImsShipmentStock, ImsSkuUnitRule
from app.models.integration import SyncJob
from app.models.rto import RTO
from app.models.shipment import Shipment, ShipmentEvent
from app.services import ims_shipment_stock_service as stock
from app.services.ims_shipment_stock_service import (
    ShipmentStockService,
    run_shipment_stock_hook,
    sweep,
)
from app.services.shipment_service import ShipmentService
from app.services.shiprocket_webhook_service import ShiprocketWebhookService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import (
    START,
    World,
    activate,
    courier_time,
    hold_automatic_rto,
)

pytestmark = pytest.mark.asyncio

OFD = "OUT FOR DELIVERY"
URL = "/api/v1/ims/shipment-stock"


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100, other_stock=50)
    await w.approve("SKU-A", ("SKU-A", 3))
    return w


async def _return(w: World, shipment_id, *quantities: tuple[int, int], notes=None):
    moves = sorted(await w.movements(shipment_id), key=lambda m: m.product_key)
    return await ShipmentStockService(w.db, await w.user()).confirm_return(
        shipment_id,
        [
            {"movement_id": m.id, "sellable_quantity": s, "damaged_quantity": d}
            for m, (s, d) in zip(moves, quantities, strict=True)
        ],
        notes,
    )


# ------------------------------------------------------------ deduction
async def test_courier_pickup_deducts_confirmed_contents_in_ims_units(world: World):
    shipment_id, awb = await world.parcel(quantity=2)
    await world.travel(awb, "PICKUP SCHEDULED", "PICKUP GENERATED", "OUT FOR PICKUP")
    assert await world.balance("SKU-A") == 100  # nothing before the courier has it

    await world.webhook(awb, "PICKED UP", 48)

    assert await world.balance("SKU-A") == 94  # 2 sold x 3 approved units
    assert await world.balance("SKU-A", world.w251) == 50
    assert await world.status(shipment_id) == ("deducted", None)
    [move] = await world.movements(shipment_id)
    assert (move.quantity, move.count_unit, move.awb, move.warehouse_id) == (
        6,
        "Bottle",
        awb,
        world.w402,
    )
    assert move.sku_breakdown[0]["sku"] == "SKU-A"
    assert move.courier_event_at == START + timedelta(hours=48)
    assert move.trigger_event_id is not None and move.created_at is not None
    row = (
        await world.db.execute(select(ImsLedger).where(ImsLedger.movement_type == "shipment_out"))
    ).scalar_one()
    assert (row.quantity_delta, row.warehouse_id, row.shipment_movement_id) == (
        -6,
        world.w402,
        move.id,
    )
    assert awb in row.notes and str(shipment_id) in row.notes


async def test_duplicates_retries_and_later_events_deduct_only_once(world: World):
    shipment_id, awb = await world.parcel()
    await world.travel(awb, "PICKED UP")
    for hours in (48, 48, 48, 60, 70):  # exact repeats and later re-attempts
        await world.webhook(awb, OFD, hours)
    await world.webhook(awb, "DELIVERED", 80)
    for _ in range(3):
        await ShipmentStockService(world.db).reconcile(shipment_id)
    await sweep(_TestSessionLocal)

    assert await world.balance("SKU-A") == 94
    assert len(await world.movements(shipment_id)) == 1
    assert await world.shipment_ledger_rows() == 1


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("IMS_SHIPMENT_STOCK_ENABLED", False),
        ("IMS_SHIPMENT_STOCK_START_AT", ""),
        ("IMS_SHIPMENT_STOCK_START_AT", "2026-11-01T00:00:00"),  # no time zone
        ("IMS_SHIPMENT_STOCK_START_AT", "not a date"),
        ("IMS_SHIPMENT_STOCK_START_AT", "2999-01-01T00:00:00+00:00"),
        ("IMS_SHIPMENT_STOCK_COUNT_REFERENCE", "  "),
        ("IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED", False),
        ("SHOPIFY_LIVE_MODE", True),
    ],
)
async def test_every_unmet_prerequisite_keeps_it_off(world: World, monkeypatch, setting, value):
    shipment_id, awb = await world.parcel()
    monkeypatch.setattr(settings, setting, value)
    assert not stock.is_configured()

    async def explode(*_a, **_k):
        raise AssertionError("must not run while off")

    monkeypatch.setattr(ShipmentStockService, "reconcile", explode)
    # Saved directly: in live mode the webhook route does not use the stored path.
    world.db.add_all(
        ShipmentEvent(
            shipment_id=shipment_id,
            status=s,
            source="shiprocket",
            event_timestamp=START + timedelta(hours=h),
        )
        for s, h in (("PICKED UP", 24), (OFD, 48))
    )
    await world.db.commit()
    await run_shipment_stock_hook(world.db, shipment_id)

    assert await world.balance("SKU-A") == 100
    assert await world.shipment_ledger_rows() == 0
    assert await sweep(_TestSessionLocal) == {"skipped": "inactive", "evaluated": 0, "failed": 0}


def test_defaults_are_off():
    fields = type(settings).model_fields
    assert fields["IMS_SHIPMENT_STOCK_ENABLED"].default is False
    assert fields["IMS_SHIPMENT_STOCK_START_AT"].default == ""
    assert fields["IMS_SHIPMENT_STOCK_COUNT_REFERENCE"].default == ""
    assert fields["IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED"].default is False


async def test_missing_warehouse_402_blocks_without_touching_others(world: World):
    from app.models.inventory_architecture import Warehouse

    shipment_id, awb = await world.parcel()
    warehouse = await world.db.get(Warehouse, world.w402)
    warehouse.is_active = False
    await world.db.commit()
    await world.travel(awb, "PICKED UP", OFD)

    assert await world.status(shipment_id) == ("blocked", "warehouse_402_unavailable")
    assert await world.balance("SKU-A", world.w251) == 50
    assert await world.shipment_ledger_rows() == 0


async def test_a_single_parcel_order_takes_its_contents_from_the_order(world: World):
    order_id, rows = await world.order(("SKU-A", 2))
    shipment_id, awb = await world.shipment(order_id)
    await world.travel(awb, "PICKED UP", OFD)

    # The order has this one AWB, so its lines are the parcel: deducted once.
    assert await world.status(shipment_id) == ("deducted", None)
    assert await world.balance("SKU-A") == 94
    assert [(a.sku, a.quantity) for a in await world.allocation(shipment_id)] == [("SKU-A", 2)]
    state = await world.state(shipment_id)
    assert state.contents_confirmed_at is not None and state.contents_confirmed_by is None
    with pytest.raises(ConflictError, match="can no longer be changed"):
        await world.confirm(shipment_id, {rows["SKU-A"]: 1})


async def test_a_hand_linked_awb_never_takes_its_contents_from_the_order(world: World):
    shipment_id, awb = await world.parcel(quantity=2, confirm=False, linked_by_hand=True)
    await world.travel(awb, "PICKED UP", OFD)

    # Staff matched this AWB to the order, not the OMS: its contents stay theirs to confirm.
    assert await world.status(shipment_id) == ("blocked", "contents_unconfirmed")
    assert await world.balance("SKU-A") == 100
    assert await world.allocation(shipment_id) == []


async def test_a_split_order_blocks_until_staff_confirm(world: World):
    order_id, rows = await world.order(("SKU-A", 2))
    shipment_id, awb = await world.shipment(order_id)
    await world.shipment(order_id)  # a second AWB of the same order
    await world.travel(awb, "PICKED UP", OFD)
    assert await world.status(shipment_id) == ("blocked", "contents_unconfirmed")
    assert await world.balance("SKU-A") == 100  # which parcel holds what is never guessed

    result = await world.confirm(shipment_id, {rows["SKU-A"]: 2})  # after OFD

    assert result["status"] == "deducted" and result["contents_locked"] is True
    assert await world.balance("SKU-A") == 94
    with pytest.raises(ConflictError, match="can no longer be changed"):
        await world.confirm(shipment_id, {rows["SKU-A"]: 1})


async def test_missing_sku_mapping_blocks_the_whole_parcel_until_approved(world: World):
    await world.item("SKU-B", stock=10)
    order_id, rows = await world.order(("SKU-A", 1), ("SKU-B", 1))
    shipment_id, awb = await world.shipment(order_id)
    await world.confirm(shipment_id, {rows["SKU-A"]: 1, rows["SKU-B"]: 1})
    await world.travel(awb, "PICKED UP", OFD)

    state = await world.state(shipment_id)
    assert (state.status, state.reason_code) == ("blocked", "sku_not_approved")
    assert state.reason_detail == {"skus": ["SKU-B"]}
    assert (await world.balance("SKU-A"), await world.balance("SKU-B")) == (100, 10)

    await world.approve("SKU-B", ("SKU-B", 1))
    await sweep(_TestSessionLocal)  # the retry worker

    assert (await world.balance("SKU-A"), await world.balance("SKU-B")) == (97, 9)


async def test_revoked_conversion_blocks_and_there_is_no_default_of_one(world: World):
    await ShipmentStockService(world.db, await world.user()).revoke_sku_rule("SKU-A")
    shipment_id, awb = await world.parcel()
    await world.travel(awb, "PICKED UP", OFD)
    assert await world.status(shipment_id) == ("blocked", "sku_not_approved")
    assert await world.balance("SKU-A") == 100


@pytest.mark.parametrize("units", [None, 0, -1, 1.5, True])
async def test_a_conversion_needs_explicit_whole_units(world: World, units):
    with pytest.raises(ValidationError):
        await ShipmentStockService(world.db, await world.user()).approve_sku_rule(
            "SKU-X",
            [
                {
                    "ims_item_id": world.items["SKU-A"],
                    "units_per_sale": units,
                    "count_unit": "Bottle",
                }
            ],
        )


async def test_one_product_has_one_counting_unit(world: World):
    with pytest.raises(ConflictError, match="already counted in 'Bottle'"):
        await world.approve("SKU-A-2PACK", ("SKU-A", 2), unit="Box")


async def test_changing_a_conversion_keeps_history(world: World):
    await world.approve("SKU-A", ("SKU-A", 5))
    rules = (await world.db.execute(select(ImsSkuUnitRule))).scalars().all()
    assert sorted((r.units_per_sale, r.revoked_at is None) for r in rules) == [
        (3, False),
        (5, True),
    ]


async def test_insufficient_stock_moves_nothing_then_retries(world: World):
    await world.item("SKU-B", stock=1)
    await world.approve("SKU-B", ("SKU-B", 1))
    order_id, rows = await world.order(("SKU-A", 2), ("SKU-B", 4))
    shipment_id, awb = await world.shipment(order_id)
    await world.confirm(shipment_id, {rows["SKU-A"]: 2, rows["SKU-B"]: 4})
    await world.travel(awb, "PICKED UP", OFD)

    state = await world.state(shipment_id)
    assert (state.status, state.reason_code) == ("blocked", "insufficient_stock")
    assert state.reason_detail["products"][0] | {"product": None} == {
        "product": None,
        "available": 1,
        "required": 4,
    }
    assert (await world.balance("SKU-A"), await world.balance("SKU-B")) == (100, 1)
    assert await world.shipment_ledger_rows() == 0

    await world.stock_in(world.w402, world.items["SKU-B"], 9)
    await sweep(_TestSessionLocal)
    assert (await world.balance("SKU-A"), await world.balance("SKU-B")) == (94, 6)


async def test_stock_in_another_warehouse_does_not_satisfy_402(world: World):
    await world.item("SKU-C", stock=0, other_stock=500)
    await world.approve("SKU-C", ("SKU-C", 1))
    shipment_id, awb = await world.parcel("SKU-C", 1)
    await world.travel(awb, "PICKED UP", OFD)
    assert await world.status(shipment_id) == ("blocked", "insufficient_stock")
    assert await world.balance("SKU-C", world.w251) == 500


# ------------------------------------------------------ split shipments
async def test_split_awbs_with_the_same_sku_deduct_only_their_own_quantities(world: World):
    order_id, rows = await world.order(("SKU-A", 5))
    first, awb1 = await world.shipment(order_id)
    second, awb2 = await world.shipment(order_id)
    await world.confirm(first, {rows["SKU-A"]: 2})
    with pytest.raises(ConflictError, match="only 3 of 5"):
        await world.confirm(second, {rows["SKU-A"]: 5})  # never the whole order again
    await world.confirm(second, {rows["SKU-A"]: 3})

    await world.travel(awb1, "PICKED UP", OFD)
    assert await world.balance("SKU-A") == 100 - 2 * 3
    await world.travel(awb2, "PICKED UP", OFD)
    assert await world.balance("SKU-A") == 100 - 5 * 3

    detail = await ShipmentStockService(world.db).detail(second)
    assert detail["active_shipments_for_order"] == 2
    assert detail["order_items"][0]["suggested_quantity"] is None  # no prefill on splits
    assert detail["order_items"][0]["confirmed_on_other_awbs"] == 2


async def test_split_awbs_with_different_products(world: World):
    await world.item("SKU-B", stock=40)
    await world.approve("SKU-B", ("SKU-B", 1))
    order_id, rows = await world.order(("SKU-A", 1), ("SKU-B", 7))
    first, awb1 = await world.shipment(order_id)
    second, awb2 = await world.shipment(order_id)
    await world.confirm(first, {rows["SKU-A"]: 1})
    await world.confirm(second, {rows["SKU-B"]: 7})
    await world.travel(awb2, "PICKED UP", OFD)
    assert (await world.balance("SKU-A"), await world.balance("SKU-B")) == (100, 33)
    await world.travel(awb1, "PICKED UP", OFD)
    assert (await world.balance("SKU-A"), await world.balance("SKU-B")) == (97, 33)


async def test_an_order_that_shrinks_after_confirmation_blocks(world: World):
    from app.models.order import OrderItem

    order_id, rows = await world.order(("SKU-A", 3))
    shipment_id, awb = await world.shipment(order_id)
    await world.confirm(shipment_id, {rows["SKU-A"]: 3})
    row = await world.db.get(OrderItem, rows["SKU-A"])
    row.quantity = 1
    await world.db.commit()
    await world.travel(awb, "PICKED UP", OFD)
    assert await world.status(shipment_id) == ("blocked", "allocation_exceeds_order")
    assert await world.balance("SKU-A") == 100


async def test_pack_sizes_share_stock_and_returns_go_back_to_the_same_records(world: World):
    await world.item("P-30", product="gum", stock=4)
    await world.item("P-60", product="gum", stock=10)
    await world.approve("P-30", ("P-30", 1), unit="Jar")
    shipment_id, awb = await world.parcel("P-30", 9)
    await world.travel(awb, "PICKED UP", OFD)
    assert (await world.balance("P-30"), await world.balance("P-60")) == (0, 5)
    assert len(await world.movements(shipment_id)) == 1  # one per product

    await world.travel(awb, "RTO INITIATED", "RTO DELIVERED", first_hour=60)
    await _return(world, shipment_id, (6, 0))
    assert (await world.balance("P-30"), await world.balance("P-60")) == (4, 7)


async def test_a_kit_deducts_each_approved_component(world: World):
    await world.item("PART-1", stock=10)
    await world.item("PART-2", stock=10)
    await world.approve("KIT-1", ("PART-1", 1), ("PART-2", 2))
    shipment_id, awb = await world.parcel("KIT-1", 3)
    await world.travel(awb, "PICKED UP", OFD)
    assert (await world.balance("PART-1"), await world.balance("PART-2")) == (7, 4)
    assert len(await world.movements(shipment_id)) == 2


# -------------------------------------------------------------- returns
async def test_rto_never_restores_until_staff_confirm_receipt(world: World):
    shipment_id, awb = await world.parcel(quantity=4)
    await world.travel(awb, "PICKED UP", OFD, "RTO INITIATED", "RTO IN TRANSIT")
    assert await world.status(shipment_id) == ("deducted", None)
    with pytest.raises(ConflictError, match="has not reported RTO Delivered"):
        await _return(world, shipment_id, (12, 0))

    await world.webhook(awb, "RTO DELIVERED", 90)
    await world.webhook(awb, "RTO DELIVERED", 90)

    assert await world.status(shipment_id) == ("awaiting_return_verification", "rto_time_unproven")
    assert await world.balance("SKU-A") == 88
    # The existing OMS workflow is unchanged: it also waits for its own verification.
    rto = (await world.db.execute(select(RTO))).scalar_one()
    assert rto.restock_status == RTORestockStatus.AWAITING_VERIFICATION


async def test_partial_and_damaged_returns_restore_only_sellable_once(world: World):
    shipment_id, awb = await world.parcel(quantity=4)  # 12 units
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")

    result = await _return(world, shipment_id, (7, 3), notes="2 never arrived")

    assert result["status"] == "return_confirmed" and result["can_confirm_return"] is False
    [deducted] = [m for m in result["movements"] if m["kind"] == "deduction"]
    assert deducted["return"] == {
        "sellable_quantity": 7,
        "damaged_quantity": 3,
        "not_received_quantity": 2,
    }
    [restored] = await world.movements(shipment_id, "restoration")
    assert (restored.quantity, restored.warehouse_id) == (7, world.w402)
    assert restored.original_movement_id == (await world.movements(shipment_id))[0].id
    assert await world.balance("SKU-A") == 95
    assert await world.balance("SKU-A", world.w251) == 50

    with pytest.raises(ConflictError, match="already been confirmed"):
        await _return(world, shipment_id, (5, 0))
    await world.webhook(awb, "RTO DELIVERED", 99)  # duplicate RTO, later
    await sweep(_TestSessionLocal)
    assert await world.balance("SKU-A") == 95
    assert await world.shipment_ledger_rows() == 2


async def test_both_movements_appear_in_inventory_history_with_shipment_details(world: World):
    from app.models.order import Order
    from app.services.ims_reports import build_report
    from app.services.ims_service import IMSService

    shipment_id, awb = await world.parcel(quantity=1)  # 1 pack of 3 units
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")
    await _return(world, shipment_id, (3, 0))

    shipment = await world.db.get(Shipment, shipment_id)
    order_number = (await world.db.get(Order, shipment.order_id)).order_number
    svc = IMSService(world.db, await world.user())
    history = await svc.list_ledger(warehouse_id=world.w402)
    rows = [r for r in history["items"] if r["shipment"]]
    by_type = {r["movement_type"]: r for r in rows}
    assert set(by_type) == {"shipment_out", "shipment_return_in"}

    out, back = by_type["shipment_out"], by_type["shipment_return_in"]
    assert out["quantity_delta"] == -3 and back["quantity_delta"] == 3
    for row in (out, back):
        assert row["warehouse"]["code"] == "402"
        assert row["item"]["name"] and row["item"]["sku"]
        assert row["occurred_at"]
        assert row["shipment"]["order_number"] == order_number
        assert row["shipment"]["order_id"] == str(shipment.order_id)
        assert row["shipment"]["awb"] == awb
        assert row["shipment"]["source"] == "Shiprocket"
    assert out["shipment"]["direction"] == "outward"
    assert out["shipment"]["courier_status"] == "Picked up by courier"
    assert back["shipment"]["direction"] == "inward"
    assert back["shipment"]["courier_status"].startswith("RTO Delivered")
    # Ordinary rows (the opening stock) carry no shipment details.
    assert all(r["shipment"] is None for r in history["items"] if r not in rows)
    # Only Warehouse 402 moved.
    other = await svc.list_ledger(warehouse_id=world.w251)
    assert all(r["shipment"] is None for r in other["items"])

    report = await build_report(svc, "inventory_history", warehouse_id=world.w402)
    cols = report["columns"]
    for row in report["rows"]:
        if row[cols.index("AWB")]:
            assert row[cols.index("Order")] == order_number
            assert row[cols.index("Source")] == "Shiprocket"
            assert row[cols.index("SKU")]
    assert sum(1 for r in report["rows"] if r[cols.index("AWB")] == awb) == 2


async def test_inventory_history_search_by_order_awb_and_reference(world: World):
    from app.core.timezone import ist_today
    from app.models.order import Order
    from app.services.ims_service import IMSService

    shipment_id, awb = await world.parcel(quantity=1)  # 3 units
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")
    await _return(world, shipment_id, (3, 0))
    other_id, other_awb = await world.parcel(quantity=1)  # a second, unrelated shipment
    await world.travel(other_awb, "PICKED UP", OFD)

    shipment = await world.db.get(Shipment, shipment_id)
    shipment.shiprocket_shipment_id = "SR-REF-778899"
    await world.db.commit()
    order_number = (await world.db.get(Order, shipment.order_id)).order_number
    ledger_before = await world.db.scalar(select(func.count()).select_from(ImsLedger))
    balance_before = await world.balance("SKU-A")
    svc = IMSService(world.db, await world.user())

    async def found(**params):
        res = await svc.list_ledger(page_size=100, **params)
        return sorted((r["movement_type"], r["quantity_delta"]) for r in res["items"])

    both = [("shipment_out", -3), ("shipment_return_in", 3)]
    assert await found(q=awb) == both
    assert await found(q=awb.lower()[2:]) == both  # partial, any case
    assert await found(q=order_number) == both
    assert await found(q="SR-REF-778899") == both  # courier reference
    [deduction] = await world.movements(shipment_id)
    ref = await world.db.scalar(
        select(ImsLedger.reference_no).where(ImsLedger.shipment_movement_id == deduction.id)
    )
    assert await found(q=ref) == [("shipment_out", -3)]  # the movement's own reference
    # The other shipment is never mixed in.
    assert await found(q=other_awb) == [("shipment_out", -3)]
    assert await found(q="NO-SUCH-AWB-123") == []
    # Product name / SKU search still works and includes these movements.
    assert set(both) <= set(await found(q="SKU-A"))

    # Existing filters still narrow the result.
    assert await found(q=awb, movement_type="shipment_out") == [("shipment_out", -3)]
    assert await found(q=awb, warehouse_id=world.w402) == both
    assert await found(q=awb, warehouse_id=world.w251) == []
    today = ist_today()
    assert await found(q=awb, date_from=today, date_to=today) == both
    yesterday = today - timedelta(days=1)
    assert await found(q=awb, date_from=yesterday, date_to=yesterday) == []

    # Summaries use the same search: only this AWB's movements count, and the
    # opening balance is still the product's true stock.
    items = await svc.item_date_summary(q=awb, date_from=today, date_to=today)
    [row] = [r for r in items["items"] if r["inward"] or r["outward"]]
    assert (row["inward"], row["outward"]) == (3, 3)
    assert row["closing"] == row["opening"] + 3 - 3
    # Opening is the product's true balance, the same as a product search shows,
    # over a range that starts after its stock was booked.
    later = await svc.item_date_summary(
        q=awb, date_from=today + timedelta(days=1), date_to=today + timedelta(days=1)
    )
    by_sku = await svc.item_date_summary(
        q="SKU-A", date_from=today + timedelta(days=1), date_to=today + timedelta(days=1)
    )
    key = row["item"]["product_key"]
    [later_row] = [r for r in later["items"] if r["item"]["product_key"] == key]
    [sku_row] = [r for r in by_sku["items"] if r["item"]["product_key"] == key]
    assert later_row["opening"] == sku_row["opening"] > 0
    assert (later_row["inward"], later_row["outward"]) == (0, 0)
    whs = await svc.warehouse_date_summary(q=awb, date_from=today, date_to=today)
    [w402] = [w for w in whs["warehouses"] if w["warehouse"]["code"] == "402"]
    assert (w402["inward"], w402["outward"]) == (3, 3)
    [w251] = [w for w in whs["warehouses"] if w["warehouse"]["code"] == "251"]
    assert (w251["inward"], w251["outward"]) == (0, 0)

    # Read-only: nothing was written.
    assert await world.db.scalar(select(func.count()).select_from(ImsLedger)) == ledger_before
    assert await world.balance("SKU-A") == balance_before


async def test_a_return_cannot_exceed_the_deduction(world: World):
    shipment_id, awb = await world.parcel(quantity=2)  # 6 units
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")
    for bad in ((7, 0), (4, 3)):
        with pytest.raises(ConflictError, match="more than the 6 units deducted"):
            await _return(world, shipment_id, bad)
    with pytest.raises(ValidationError):
        await _return(world, shipment_id, (-1, 0))
    service = ShipmentStockService(world.db, await world.user())
    for lines in (
        [],
        [{"movement_id": uuid.uuid4(), "sellable_quantity": 1, "damaged_quantity": 0}],
    ):
        with pytest.raises(ValidationError, match="every deducted product"):
            await service.confirm_return(shipment_id, lines)
    assert await world.balance("SKU-A") == 94


async def test_all_damaged_restores_nothing(world: World):
    shipment_id, awb = await world.parcel()
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")
    await _return(world, shipment_id, (0, 6))
    assert await world.balance("SKU-A") == 94
    assert await world.movements(shipment_id, "restoration") == []
    assert (await world.status(shipment_id))[0] == "return_confirmed"


async def test_a_confirmed_return_frees_the_quantity_for_a_reshipment(world: World):
    order_id, rows = await world.order(("SKU-A", 2))
    first, awb = await world.shipment(order_id)
    await world.confirm(first, {rows["SKU-A"]: 2})
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")
    second, _ = await world.shipment(order_id)
    with pytest.raises(ConflictError):
        await world.confirm(second, {rows["SKU-A"]: 2})
    await _return(world, first, (6, 0))
    await world.confirm(second, {rows["SKU-A"]: 2})


# ---------------------------------------------- missing / late / odd events
async def test_later_statuses_without_a_pickup_scan_deduct_nothing(world: World):
    delivered, awb1 = await world.parcel()
    await world.travel(awb1, "IN TRANSIT", "DELIVERED")
    assert await world.status(delivered) == ("needs_review", "delivered_without_pickup")
    ndr, awb2 = await world.parcel()
    await world.travel(awb2, "UNDELIVERED")
    assert await world.status(ndr) == ("needs_review", "no_reliable_pickup_scan")
    assert await world.balance("SKU-A") == 100

    await world.webhook(awb1, "PICKED UP", 23.5)  # the missing scan arrives late
    assert await world.status(delivered) == ("deducted", None)
    assert await world.balance("SKU-A") == 94


async def test_return_reported_before_the_pickup_scan(world: World):
    shipment_id, awb = await world.parcel()
    await world.webhook(awb, "RTO DELIVERED", 90)
    assert await world.status(shipment_id) == ("needs_review", "returned_without_deduction")
    with pytest.raises(ConflictError, match="nothing to restore"):
        await ShipmentStockService(world.db, await world.user()).confirm_return(shipment_id, [])

    await world.webhook(awb, "PICKED UP", 48)  # arrives late, happened earlier

    assert await world.status(shipment_id) == ("awaiting_return_verification", None)
    assert await world.balance("SKU-A") == 94


async def test_out_for_delivery_alone_never_deducts_and_a_late_pickup_deducts_once(
    world: World,
):
    """Picked Up is the only trigger: Out for Delivery or Delivered without a
    pickup scan are held for review, never deducted."""
    shipment_id, awb = await world.parcel()
    await world.webhook(awb, OFD, 48)
    await world.webhook(awb, OFD, 48)
    assert await world.status(shipment_id) == ("needs_review", "no_reliable_pickup_scan")
    assert await world.balance("SKU-A") == 100
    await world.webhook(awb, "DELIVERED", 50)
    assert await world.balance("SKU-A") == 100
    await world.webhook(awb, "PICKED UP", 24)  # the missed pickup scan arrives afterwards
    assert await world.status(shipment_id) == ("deducted", None)
    assert await world.balance("SKU-A") == 94
    await world.webhook(awb, "PICKED UP", 24)  # repeated scans and a sweep
    await world.webhook(awb, OFD, 47)
    await sweep(_TestSessionLocal)
    assert await world.status(shipment_id) == ("deducted", None)
    assert await world.balance("SKU-A") == 94
    assert len(await world.movements(shipment_id)) == 1


async def test_pickup_then_out_for_delivery_deducts_once(world: World):
    shipment_id, awb = await world.parcel()
    await world.webhook(awb, "PICKED UP", 72)
    assert await world.balance("SKU-A") == 94
    await world.webhook(awb, OFD, 48)
    await world.webhook(awb, OFD, 48)
    assert await world.status(shipment_id) == ("deducted", None)
    assert await world.balance("SKU-A") == 94


@pytest.mark.parametrize(
    ("pickup_hours", "expected"),
    [
        (-48, ("not_eligible", "dispatched_before_start")),
        (None, ("needs_review", "no_reliable_pickup_scan")),  # webhook stamped "now"
    ],
)
async def test_historical_or_unproven_shipments_never_move_stock(
    world: World, pickup_hours, expected
):
    shipment_id, awb = await world.parcel()
    await world.webhook(awb, "PICKED UP", pickup_hours)
    await world.webhook(awb, OFD, 48)
    await sweep(_TestSessionLocal)
    assert await world.status(shipment_id) == expected
    assert await world.balance("SKU-A") == 100


async def test_late_or_repeated_pickup_scans_are_processed_not_crashed(world: World):
    """Regression: comparing a courier time with the stored pickup time raised."""
    shipment_id, awb = await world.parcel()
    await world.webhook(awb, "IN TRANSIT", 30)  # sets the stored pickup time
    await world.webhook(awb, "PICKED UP", 24)  # earlier scan arriving late
    await world.webhook(awb, "PICKED UP", 26)
    shipment = await world.db.get(Shipment, shipment_id, populate_existing=True)
    assert shipment.pickup_date == START + timedelta(hours=24)


async def test_old_shipment_with_stored_pickup_date_is_not_eligible(world: World):
    shipment_id, awb = await world.parcel()
    shipment = await world.db.get(Shipment, shipment_id)
    shipment.pickup_date = START - timedelta(days=1)
    await world.db.commit()
    await world.travel(awb, "PICKED UP", OFD)
    assert await world.status(shipment_id) == ("not_eligible", "dispatched_before_start")


async def test_cancellation(world: World):
    before, awb1 = await world.parcel()
    await world.travel(awb1, "CANCELLED")
    assert await world.status(before) == ("cancelled", None)
    after, awb2 = await world.parcel()
    await world.travel(awb2, "PICKED UP", OFD, "CANCELLED")
    assert await world.status(after) == ("needs_review", "cancelled_after_deduction")
    assert await world.balance("SKU-A") == 94  # no automatic restore
    cancelled_first, awb3 = await world.parcel()
    shipment = await world.db.get(Shipment, cancelled_first)
    shipment.current_status = ShipmentStatus.CANCELLED  # OMS cancel, no event
    await world.db.commit()
    await world.db.refresh(shipment)
    world.db.add_all(
        ShipmentEvent(
            shipment_id=cancelled_first,
            status=s,
            source="shiprocket",
            event_timestamp=START + timedelta(hours=h),
        )
        for s, h in (("PICKED UP", 24), (OFD, 48))
    )
    await world.db.commit()
    await ShipmentStockService(world.db).reconcile(cancelled_first)
    assert await world.status(cancelled_first) == ("needs_review", "cancelled_after_pickup")
    assert await world.balance("SKU-A") == 94


async def test_handled_manually_stops_a_late_scan_deducting_twice(world: World):
    shipment_id, awb = await world.parcel()
    await world.travel(awb, "IN TRANSIT", "DELIVERED")
    service = ShipmentStockService(world.db, await world.user())
    with pytest.raises(ValidationError):
        await service.mark_handled_manually(shipment_id, "  ")
    result = await service.mark_handled_manually(shipment_id, "Adjusted 6 bottles by hand")
    assert result["status"] == "not_eligible" and result["reason_code"] == "handled_manually"
    assert result["can_mark_manual"] is False and result["contents_locked"] is True

    await world.webhook(awb, "PICKED UP", 23.5)  # the missed scan arrives late
    await ShipmentStockService(world.db).reconcile(shipment_id)
    await sweep(_TestSessionLocal)

    assert await world.balance("SKU-A") == 100
    assert await world.status(shipment_id) == ("not_eligible", "handled_manually")
    with pytest.raises(ConflictError, match="handled manually"):
        await world.confirm(shipment_id, {})


async def test_a_deducted_shipment_cannot_be_marked_manual(world: World):
    shipment_id, awb = await world.parcel()
    await world.travel(awb, "PICKED UP", OFD)
    with pytest.raises(ConflictError, match="already deducted"):
        await ShipmentStockService(world.db, await world.user()).mark_handled_manually(
            shipment_id, "by hand"
        )


async def test_sweep_revisits_only_shipments_that_can_have_changed(world: World, monkeypatch):
    settled, awb1 = await world.parcel()
    await world.travel(awb1, "PICKED UP", OFD)
    await world.item("SKU-D", stock=0)
    await world.approve("SKU-D", ("SKU-D", 1))
    blocked, awb2 = await world.parcel("SKU-D", 1)
    await world.travel(awb2, "PICKED UP", OFD)
    seen: list = []
    original = ShipmentStockService.reconcile

    async def spy(self, shipment_id):
        seen.append(shipment_id)
        return await original(self, shipment_id)

    monkeypatch.setattr(ShipmentStockService, "reconcile", spy)
    await sweep(_TestSessionLocal)
    assert seen == [blocked]

    seen.clear()
    world.db.add(
        ShipmentEvent(
            shipment_id=settled,
            status="RTO DELIVERED",
            source="shiprocket",
            event_timestamp=START + timedelta(hours=90),
        )
    )
    await world.db.commit()  # saved, but the immediate hook never ran
    await sweep(_TestSessionLocal)
    assert sorted(seen) == sorted([blocked, settled])
    assert await world.status(settled) == ("awaiting_return_verification", "rto_time_unproven")


async def test_current_status_alone_never_moves_stock(world: World):
    shipment_id, _ = await world.parcel()
    shipment = await world.db.get(Shipment, shipment_id)
    shipment.current_status = ShipmentStatus.OUT_FOR_DELIVERY  # e.g. the scheduled pull
    await world.db.commit()
    await ShipmentStockService(world.db).reconcile(shipment_id)
    await sweep(_TestSessionLocal)
    assert await world.balance("SKU-A") == 100


@pytest.mark.parametrize("source", ["manual", "system", "nimbuspost", "nimbuspost_webhook"])
async def test_only_real_courier_events_count(world: World, source):
    shipment_id, _ = await world.parcel()
    for status, hours in (("PICKED UP", 24), (OFD, 48)):
        await ShipmentService(world.db).add_tracking_event(
            shipment_id,
            external_event_id=None,
            status=status,
            location=None,
            event_timestamp=START + timedelta(hours=hours),
            description=None,
            courier_name=None,
            source=source,
        )
    await ShipmentStockService(world.db).reconcile(shipment_id)
    await sweep(_TestSessionLocal)
    assert await world.balance("SKU-A") == 100


async def test_manual_stock_changes_are_preserved(world: World):
    shipment_id, awb = await world.parcel()
    await world.stock_in(world.w402, world.items["SKU-A"], 11)  # manual entry meanwhile
    await world.travel(awb, "PICKED UP", OFD)
    await world.stock_in(world.w402, world.items["SKU-A"], 5)
    await world.travel(awb, "RTO DELIVERED", first_hour=70)
    await _return(world, shipment_id, (6, 0))
    assert await world.balance("SKU-A") == 116


async def test_a_stock_failure_never_blocks_tracking(world: World, monkeypatch):
    shipment_id, awb = await world.parcel()

    async def boom(*_a, **_k):
        raise RuntimeError("stock exploded")

    monkeypatch.setattr(ShipmentStockService, "_deduct", boom)
    await world.travel(awb, "PICKED UP", OFD)  # must not raise

    events = await world.db.scalar(
        select(func.count())
        .select_from(ShipmentEvent)
        .where(ShipmentEvent.shipment_id == shipment_id)
    )
    assert events == 2 and await world.shipment_ledger_rows() == 0
    monkeypatch.undo()
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)
    await sweep(_TestSessionLocal)  # interrupted work is recovered
    assert await world.balance("SKU-A") == 94


async def test_bulk_tracking_refresh_also_triggers_stock(world: World):
    shipment_id, awb = await world.parcel()
    job = SyncJob(
        integration_id=await _integration(world.db),
        entity_type="tracking",
        sync_type=SyncType.FULL,
    )
    world.db.add(job)
    await world.db.commit()

    class Adapter:
        async def get_tracking(self, value: str):
            assert value == awb
            return {
                "tracking_data": {
                    "shipment_track_activities": [
                        {"id": "2", "status": OFD, "date": courier_time(48)},
                        {"id": "1", "status": "PICKED UP", "date": courier_time(24)},
                    ]
                }
            }

    await refresh_tracking(world.db, job.id, Adapter())

    assert await world.balance("SKU-A") == 94
    assert await world.status(shipment_id) == ("deducted", None)


async def _integration(db: AsyncSession) -> uuid.UUID:
    from app.models.enums import IntegrationStatus, IntegrationType
    from app.models.integration import Integration

    row = Integration(
        name="Shiprocket",
        code="shiprocket",
        type=IntegrationType.COURIER,
        status=IntegrationStatus.CONNECTED,
    )
    db.add(row)
    await db.commit()
    return row.id


async def test_movement_records_are_append_only(world: World):
    shipment_id, awb = await world.parcel()
    await world.travel(awb, "PICKED UP", OFD)
    [move] = await world.movements(shipment_id)
    move.quantity = 1
    with pytest.raises(ValueError, match="immutable"):
        await world.db.commit()
    await world.db.rollback()


# ------------------------------------------------------------------ API
async def test_api_permissions_validation_and_review_flow(
    db_session, client, make_authenticated_client, world: World
):
    order_id, rows = await world.order(("SKU-A", 2))
    shipment_id, awb = await world.shipment(order_id)
    assert (await client.get(f"{URL}/status")).status_code == 401
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="o@x.com"
    )
    assert (await outsider.get(f"{URL}/shipments")).status_code == 403

    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="r@x.com"
    )
    body = {"lines": [{"order_item_id": str(rows["SKU-A"]), "quantity": 2}], "parcel_checked": True}
    rule = {
        "sku": "NEW",
        "components": [
            {"ims_item_id": str(world.items["SKU-A"]), "units_per_sale": 1, "count_unit": "Bottle"}
        ],
    }
    assert (await reader.get(f"{URL}/status")).json()["data"]["active"] is True
    found = (await reader.get(f"{URL}/lookup?q={awb}")).json()["data"]["items"]
    assert [f["shipment_id"] for f in found] == [str(shipment_id)]
    detail = (await reader.get(f"{URL}/shipments/{shipment_id}")).json()["data"]
    assert detail["status"] is None and detail["order_items"][0]["suggested_quantity"] == 2
    assert (
        await reader.put(f"{URL}/shipments/{shipment_id}/contents", json=body)
    ).status_code == 403
    assert (await reader.put(f"{URL}/sku-rules", json=rule)).status_code == 403

    writer = await make_authenticated_client(
        db_session, permission_codes=["ims.read", "ims.stock.write"], email="w@x.com"
    )
    assert (await writer.put(f"{URL}/sku-rules", json=rule)).status_code == 403
    path = f"{URL}/shipments/{shipment_id}/contents"
    assert (await writer.put(path, json={**body, "parcel_checked": False})).status_code == 422
    for quantity in (0, 1.5, "2", None):
        bad = {**body, "lines": [{"order_item_id": str(rows["SKU-A"]), "quantity": quantity}]}
        assert (await writer.put(path, json=bad)).status_code == 422
    assert (await writer.put(path, json=body)).status_code == 200

    manager = await make_authenticated_client(
        db_session, permission_codes=["ims.read", "ims.manage"], email="m@x.com"
    )
    no_units = {
        "sku": "NEW",
        "components": [{"ims_item_id": str(world.items["SKU-A"]), "count_unit": "Bottle"}],
    }
    assert (await manager.put(f"{URL}/sku-rules", json=no_units)).status_code == 422
    assert (await manager.put(f"{URL}/sku-rules", json=rule)).status_code == 200
    listed = (await reader.get(f"{URL}/sku-rules")).json()["data"]["items"]
    assert {r["sku"]: r["approved"] for r in listed} == {"NEW": True, "SKU-A": True}
    assert (await manager.post(f"{URL}/sku-rules/revoke", json={"sku": "NEW"})).status_code == 200

    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")
    queue = (await reader.get(f"{URL}/shipments?view=action")).json()["data"]
    assert [(i["awb"], i["status"]) for i in queue["items"]] == [
        (awb, "awaiting_return_verification")
    ]
    detail = (await reader.get(f"{URL}/shipments/{shipment_id}")).json()["data"]
    movement = detail["movements"][0]["movement_id"]
    receipt = {
        "lines": [{"movement_id": movement, "sellable_quantity": 4, "damaged_quantity": 1}],
        "physically_received": True,
    }
    path = f"{URL}/shipments/{shipment_id}/return-receipt"
    assert (await reader.post(path, json=receipt)).status_code == 403
    assert (
        await writer.post(path, json={**receipt, "physically_received": False})
    ).status_code == 422
    assert (await writer.post(path, json=receipt)).status_code == 200
    assert (await writer.post(path, json=receipt)).status_code == 409
    assert await world.balance("SKU-A") == 98

    ledger = (await reader.get("/api/v1/ims/ledger?page_size=50")).json()["data"]["items"]
    assert {"shipment_out", "shipment_return_in"} <= {m["movement_type"] for m in ledger}


async def test_contents_can_be_prepared_while_off_without_moving_stock(world: World, monkeypatch):
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_ENABLED", False)
    shipment_id, _ = await world.parcel()
    assert (await world.state(shipment_id)).contents_confirmed_at is not None
    assert await world.balance("SKU-A") == 100
    status = await stock.activation_status(world.db)
    assert status["active"] is False and "switched off" in status["blockers"][0]
    assert await world.db.scalar(select(func.count()).select_from(ImsShipmentStock)) == 1


async def test_a_deactivated_sku_is_not_deducted_until_reactivated(world: World):
    from app.models.ims_sku import SOURCE_SYNCED, ImsSku

    shipment_id, awb = await world.parcel("SKU-A", 2)
    row = ImsSku(sku="SKU-A", sku_key="sku-a", name="A", source=SOURCE_SYNCED, is_active=False)
    world.db.add(row)
    await world.db.commit()
    before = await world.balance("SKU-A")

    await world.travel(awb, "PICKED UP", "OUT FOR DELIVERY")
    assert await world.status(shipment_id) == ("blocked", "sku_deactivated")
    assert await world.balance("SKU-A") == before and await world.shipment_ledger_rows() == 0

    row.is_active = True
    await world.db.commit()
    await ShipmentStockService(world.db).reconcile(shipment_id)
    assert await world.balance("SKU-A") == before - 6  # 2 packs x 3 units
    assert await world.shipment_ledger_rows() == 1


async def test_a_return_of_a_deactivated_sku_is_received_without_reactivating(world: World):
    from app.models.ims_sku import SOURCE_SYNCED, ImsSku

    shipment_id, awb = await world.parcel("SKU-A", 2)
    await world.travel(awb, "PICKED UP", "OUT FOR DELIVERY", "RTO DELIVERED")
    row = ImsSku(sku="SKU-A", sku_key="sku-a", name="A", source=SOURCE_SYNCED, is_active=False)
    world.db.add(row)
    await world.db.commit()
    after_deduction = await world.balance("SKU-A")
    [move] = await world.movements(shipment_id)

    await ShipmentStockService(world.db, await world.user()).confirm_return(
        shipment_id,
        [{"movement_id": move.id, "sellable_quantity": 4, "damaged_quantity": 1}],
        warehouse_id=world.w402,
    )
    assert await world.balance("SKU-A") == after_deduction + 4  # 6 out: 4 sellable back
    await world.db.refresh(row)
    assert row.is_active is False


@pytest.mark.parametrize("new_shipment_id", [None, "SR-SECOND"])
async def test_a_second_parcel_never_moves_the_first_parcels_stock(world: World, new_shipment_id):
    """Split order, only the first parcel known to the OMS: a scan for another
    AWB must not be applied to it."""
    from app.models.order import Order

    from tests.ims_shipment_stock_helpers import courier_time

    order_id, rows = await world.order(("SKU-A", 5))
    first, _ = await world.shipment(order_id)
    await world.confirm(first, {rows["SKU-A"]: 2})
    order = await world.db.get(Order, order_id)
    before = await world.balance("SKU-A")
    payload = {
        "awb": "AWB-SECOND-PARCEL",
        "current_status": "OUT FOR DELIVERY",
        "current_timestamp": courier_time(30),
        "channel_order_id": order.order_number,
    }
    if new_shipment_id:
        payload["shipment_id"] = new_shipment_id

    result = await ShiprocketWebhookService(world.db).apply_tracking_webhook(payload)

    assert result.shipment_id != first
    assert await world.balance("SKU-A") == before
    assert await world.movements(first) == []
    if new_shipment_id is None:
        assert result.matched is False  # held for a person: nothing to key it on
        assert result.match_strategy == "awb_differs_from_order_shipment"


async def test_a_pickup_soon_after_the_start_deducts_when_its_time_is_unshifted(world: World):
    """A courier time saved after the moment it names cannot be an IST time
    stored 5h30 early, so a pickup 3 hours after the start counts."""
    shipment_id, awb = await world.parcel()
    await world.webhook(awb, "PICKED UP", 3)
    assert await world.status(shipment_id) == ("deducted", None)
    assert await world.balance("SKU-A") == 94


async def test_a_pickup_time_that_looks_shifted_near_the_start_is_held(
    world: World, monkeypatch
):
    """A Shiprocket time that lies after its own save time may be IST stored as
    UTC: within 5h30 of the start it is held, never deducted."""
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_ENABLED", False)
    shipment_id, awb = await world.parcel()
    await world.webhook(awb, "PICKED UP", 3)
    query = select(ShipmentEvent).where(ShipmentEvent.shipment_id == shipment_id)
    [event] = (await world.db.execute(query)).scalars().all()
    event.created_at = event.event_timestamp - timedelta(hours=1)  # saved "before" it happened
    await world.db.commit()
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)
    await sweep(_TestSessionLocal)
    assert await world.status(shipment_id) == ("needs_review", "too_close_to_start_time")
    assert await world.balance("SKU-A") == 100


async def test_a_parcel_booked_before_the_start_but_picked_up_after_deducts_once(
    world: World,
):
    """The boundary is the pickup time, not when the OMS shipment was created."""
    shipment_id, awb = await world.parcel()
    shipment = await world.db.get(Shipment, shipment_id)
    shipment.created_at = START - timedelta(days=2)
    await world.db.commit()
    await world.webhook(awb, "PICKED UP", 5)
    await world.webhook(awb, "PICKED UP", 5)
    await sweep(_TestSessionLocal)
    assert await world.status(shipment_id) == ("deducted", None)
    assert await world.balance("SKU-A") == 94


async def test_a_state_settled_by_the_old_creation_rule_is_reevaluated(world: World):
    """Parcels marked "created before activation" under the earlier rule are
    looked at again by the sweep and judged by their pickup time."""
    shipment_id, awb = await world.parcel()
    await world.webhook(awb, "PICKED UP", 5)
    before = await world.balance("SKU-A")
    picked_early, awb_early = await world.parcel()
    await world.webhook(awb_early, "PICKED UP", -5)
    for sid in (picked_early,):
        state = await world.state(sid)
        state.status, state.reason_code = "not_eligible", "created_before_activation"
    await world.db.commit()
    await sweep(_TestSessionLocal)
    assert await world.status(picked_early) == ("not_eligible", "dispatched_before_start")
    assert await world.balance("SKU-A") == before
