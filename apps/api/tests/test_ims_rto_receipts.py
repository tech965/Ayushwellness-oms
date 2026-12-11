"""NimbusPost returns without a warehouse 402 deduction: receipt, one-time stock
reconciliation, webhook/sync ordering, late scans, Shiprocket regressions and
report totals. Real services and real-format payloads; no network."""

from __future__ import annotations

import uuid
from datetime import timedelta
from io import BytesIO

import pytest
from app.core.config import settings
from app.core.exceptions import ConflictError, ValidationError
from app.core.timezone import ist_today
from app.models.enums import InventoryMovementType, RTORestockStatus
from app.models.ims import ImsAdjustment, ImsBalance, ImsLedger
from app.models.ims_rto import ImsRtoReceipt, ImsRtoReceiptLine, ImsRtoReconciliation
from app.models.ims_shipment_stock import ImsShipmentMovement
from app.models.inventory import InventoryMovement
from app.models.product import Product, ProductVariant
from app.models.rto import RTO
from app.models.shipment import Shipment, ShipmentEvent
from app.services.courier_monitoring_service import damaged_or_lost
from app.services.ims_delivered_products import DeliveredProducts, rto_xlsx
from app.services.ims_delivery_report import DeliveryReport, to_xlsx
from app.services.ims_rto_receipt_service import RtoReceiptService
from app.services.ims_shipment_stock_service import ShipmentStockService, sweep
from app.services.rto_service import RTOService
from openpyxl import load_workbook
from sqlalchemy import func, select

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import START, World, activate, hold_automatic_rto
from tests.test_ims_shipment_stock_nimbuspost import nimbus_parcel, send, travel
from tests.test_nimbuspost_sync import FakeNimbus, record, run, scan

pytestmark = pytest.mark.asyncio
URL = "/api/v1/ims/shipment-stock"


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)


@pytest.fixture
async def world(db_session) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100, other_stock=50)
    await w.item("SKU-B", stock=40)
    await w.approve("SKU-A", ("SKU-A", 3))
    await w.approve("SKU-B", ("SKU-B", 1))
    return w


def switch_off(monkeypatch) -> None:
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_ENABLED", False)


async def service(w: World) -> RtoReceiptService:
    return RtoReceiptService(w.db, await w.user())


async def returned_parcel(w: World, *lines: tuple[str, int]):
    """A NimbusPost parcel with confirmed contents that the courier brought back
    without ever reporting a pickup, so nothing was deducted."""
    shipment_id, awb, order_id = await nimbus_parcel(w, *lines)
    await travel(w, awb, "IT", "RT", "RT-DL")
    return shipment_id, awb, order_id


async def receipt_lines(w: World, shipment_id, counts: dict[str, tuple[int, int]]):
    """counts: SKU -> (sellable, damaged), in IMS units."""
    block = await (await service(w)).shipment_block(shipment_id)
    out = []
    for line in block["expected"]:
        sellable, damaged = counts[line["skus"][0]]
        out.append(
            {
                "product_key": line["product_key"],
                "expected_quantity": line["expected_quantity"],
                "sellable_quantity": sellable,
                "damaged_quantity": damaged,
            }
        )
    return out


async def receive(w: World, shipment_id, counts: dict[str, tuple[int, int]]) -> dict:
    lines = await receipt_lines(w, shipment_id, counts)
    return await (await service(w)).receive(shipment_id, lines, "counted at the desk")


async def stock_picture(w: World) -> tuple:
    w.db.expire_all()
    balances = sorted(
        (str(b.warehouse_id), str(b.item_id), int(b.quantity))
        for b in (await w.db.execute(select(ImsBalance))).scalars()
    )
    ledger = await w.db.scalar(select(func.count()).select_from(ImsLedger))
    adjustments = await w.db.scalar(select(func.count()).select_from(ImsAdjustment))
    return balances, ledger, adjustments


async def count(w: World, model, *conditions) -> int:
    return await w.db.scalar(select(func.count()).select_from(model).where(*conditions))


# ------------------------------------------------------------------ receipt
async def test_receipt_records_three_classes_and_changes_no_stock(world: World):
    shipment_id, awb, _ = await returned_parcel(world, ("SKU-A", 2), ("SKU-B", 5))
    before = await stock_picture(world)

    data = await receive(world, shipment_id, {"SKU-A": (3, 2), "SKU-B": (5, 0)})

    got = {
        line["skus"][0]: (
            line["expected_quantity"], line["sellable_quantity"],
            line["damaged_quantity"], line["missing_quantity"],
        )
        for line in data["lines"]
    }
    assert got == {"SKU-A": (6, 3, 2, 1), "SKU-B": (5, 5, 0, 0)}
    assert data["awb"] == awb and data["reconciliation"] is None
    assert await stock_picture(world) == before
    assert await world.status(shipment_id) == ("return_confirmed", "received_without_deduction")
    assert await count(world, ImsShipmentMovement) == 0


async def test_receipt_works_while_automation_is_off(world: World, monkeypatch):
    switch_off(monkeypatch)
    shipment_id, _, _ = await returned_parcel(world)
    before = await stock_picture(world)

    listed = await (await service(world)).list_returns(view="awaiting")
    await receive(world, shipment_id, {"SKU-A": (6, 0)})

    assert [i["shipment_id"] for i in listed["items"]] == [str(shipment_id)]
    assert listed["items"][0]["has_deduction"] is False
    assert await stock_picture(world) == before
    after = await (await service(world)).list_returns(view="awaiting")
    assert after["items"] == [] and after["counts"] == {
        "awaiting": 0, "unreconciled": 1, "reconciled": 0}


async def test_no_receipt_without_courier_rto_delivered(world: World):
    shipment_id, awb, _ = await nimbus_parcel(world)
    await travel(world, awb, "IT", "RT", "RT-IT", "RT-OFD", "RT-UD")
    block = await (await service(world)).shipment_block(shipment_id)

    assert block["can_receive"] is False and block["expected"] == []
    with pytest.raises(ConflictError, match="has not reported RTO Delivered"):
        await (await service(world)).receive(
            shipment_id,
            [{"product_key": "x", "expected_quantity": 1, "sellable_quantity": 0,
              "damaged_quantity": 0}],
        )
    assert await count(world, ImsRtoReceipt) == 0


async def test_receipt_needs_confirmed_contents_and_approved_conversions(world: World):
    order_id, rows = await world.order(("SKU-A", 2))
    shipment = Shipment(order_id=order_id, awb="NPNEW1", source_system="nimbuspost",
                        external_id="NPNEW1")
    world.db.add(shipment)
    await world.db.commit()
    shipment_id = shipment.id
    await travel(world, "NPNEW1", "IT", "RT-DL")
    line = [{"product_key": "x", "expected_quantity": 6, "sellable_quantity": 6,
             "damaged_quantity": 0}]

    assert (await (await service(world)).shipment_block(shipment_id))["blocker"] == (
        "contents_unconfirmed")
    with pytest.raises(ConflictError, match="Confirm what was in this parcel"):
        await (await service(world)).receive(shipment_id, line)

    await world.confirm(shipment_id, {rows["SKU-A"]: 2})
    await ShipmentStockService(world.db, await world.user()).revoke_sku_rule("SKU-A")
    block = await (await service(world)).shipment_block(shipment_id)
    assert (block["blocker"], block["blocker_skus"], block["can_receive"]) == (
        "sku_not_approved", ["SKU-A"], False)
    with pytest.raises(ConflictError, match="Approve a unit conversion first for: SKU-A"):
        await (await service(world)).receive(shipment_id, line)
    assert await count(world, ImsRtoReceipt) == 0

    await world.approve("SKU-A", ("SKU-A", 3))
    await receive(world, shipment_id, {"SKU-A": (6, 0)})


async def test_receipt_rejects_wrong_quantities(world: World):
    shipment_id, _, _ = await returned_parcel(world, ("SKU-A", 2), ("SKU-B", 5))
    good = await receipt_lines(world, shipment_id, {"SKU-A": (6, 0), "SKU-B": (5, 0)})
    first = good[0]

    for lines, error in (
        (good[:1], ValidationError),  # a product left out
        ([*good, first], ValidationError),  # a product twice
        ([{**first, "sellable_quantity": first["expected_quantity"], "damaged_quantity": 1},
          good[1]], ConflictError),  # more than expected
        ([{**first, "sellable_quantity": -1}, good[1]], ValidationError),
        ([{**first, "sellable_quantity": 1.5}, good[1]], ValidationError),
        ([{**first, "expected_quantity": first["expected_quantity"] + 1}, good[1]],
         ConflictError),  # the screen showed something else
    ):
        with pytest.raises(error):
            await (await service(world)).receive(shipment_id, lines)
    assert await count(world, ImsRtoReceipt) == 0
    assert await count(world, ImsRtoReceiptLine) == 0


async def test_second_submission_is_refused(world: World):
    shipment_id, _, _ = await returned_parcel(world)
    lines = await receipt_lines(world, shipment_id, {"SKU-A": (6, 0)})
    await (await service(world)).receive(shipment_id, lines)

    for _ in range(3):
        with pytest.raises(ConflictError, match="already been confirmed"):
            await (await service(world)).receive(shipment_id, lines)

    assert await count(world, ImsRtoReceipt) == 1 and await count(world, ImsRtoReceiptLine) == 1


async def test_records_are_immutable(world: World):
    shipment_id, _, _ = await returned_parcel(world)
    await receive(world, shipment_id, {"SKU-A": (6, 0)})
    line = (await world.db.execute(select(ImsRtoReceiptLine))).scalar_one()
    line.sellable_quantity = 0
    with pytest.raises(ValueError, match="immutable"):
        await world.db.commit()
    await world.db.rollback()


# ------------------------------------------------------------ reconciliation
@pytest.mark.parametrize(
    ("decision", "change", "types"),
    [
        # SKU-A: 6 expected = 3 sellable + 2 damaged + 1 missing; stock 100.
        ("still_in_stock", -3, ["damaged", "missing"]),
        ("already_removed", +3, ["adjustment_in"]),
        ("handled_elsewhere", 0, []),
    ],
)
async def test_each_decision_applies_exactly_its_own_change_once(
    world: World, decision, change, types
):
    shipment_id, _, _ = await returned_parcel(world)
    receipt = await receive(world, shipment_id, {"SKU-A": (3, 2)})
    receipt_id = uuid.UUID(receipt["receipt_id"])
    preview = {o["decision"]: o["changes"] for o in receipt["options"]}
    assert sum(c["quantity_change"] for c in preview[decision]) == change
    before = await count(world, ImsLedger)

    data = await (await service(world)).reconcile(receipt_id, decision, "checked the count sheet")

    assert await world.balance("SKU-A") == 100 + change
    assert await world.balance("SKU-A", world.w251) == 50
    rows = (
        await world.db.execute(
            select(ImsLedger.movement_type).where(ImsLedger.adjustment_id.is_not(None))
            .where(ImsLedger.notes.contains("NimbusPost return"))
        )
    ).scalars().all()
    assert sorted(rows) == types and await count(world, ImsLedger) == before + len(types)
    assert data["reconciliation"]["decision"] == decision and data["options"] is None
    for other in ("still_in_stock", "already_removed", "handled_elsewhere"):
        with pytest.raises(ConflictError, match="already been reconciled"):
            await (await service(world)).reconcile(receipt_id, other, "try again")
    assert await world.balance("SKU-A") == 100 + change
    assert await count(world, ImsRtoReconciliation) == 1


async def test_decision_must_be_chosen_and_explained(world: World):
    shipment_id, _, _ = await returned_parcel(world)
    receipt_id = uuid.UUID((await receive(world, shipment_id, {"SKU-A": (6, 0)}))["receipt_id"])
    before = await stock_picture(world)

    for decision, note in (("", "checked"), ("auto", "checked"), ("already_removed", "  ")):
        with pytest.raises(ValidationError):
            await (await service(world)).reconcile(receipt_id, decision, note)
    assert await stock_picture(world) == before


async def test_insufficient_stock_writes_nothing(world: World):
    await world.item("SKU-C", stock=2)
    await world.approve("SKU-C", ("SKU-C", 5))
    shipment_id, _, _ = await returned_parcel(world, ("SKU-A", 1), ("SKU-C", 1))
    receipt = await receive(world, shipment_id, {"SKU-A": (0, 3), "SKU-C": (0, 5)})
    receipt_id = uuid.UUID(receipt["receipt_id"])
    before = await stock_picture(world)

    with pytest.raises(ConflictError, match="Insufficient stock"):
        await (await service(world)).reconcile(receipt_id, "still_in_stock", "checked")

    assert await stock_picture(world) == before
    assert await count(world, ImsRtoReconciliation) == 0
    # Another explicit choice is still possible.
    await (await service(world)).reconcile(receipt_id, "handled_elsewhere", "counted separately")


async def test_manual_entries_since_dispatch_are_shown_to_the_reconciler(world: World):
    shipment_id, _, _ = await returned_parcel(world)
    await world.stock_in(world.w402, world.items["SKU-A"], 6)  # someone added them by hand

    receipt = await receive(world, shipment_id, {"SKU-A": (6, 0)})

    assert 6 in [e["quantity_change"] for e in receipt["related_entries"]]


# ------------------------------------------------- late scans and automation
@pytest.mark.parametrize("automation", ["on", "switched on later"])
async def test_late_scans_after_a_receipt_never_deduct(world: World, monkeypatch, automation):
    if automation != "on":
        switch_off(monkeypatch)
    shipment_id, awb, _ = await returned_parcel(world)
    await receive(world, shipment_id, {"SKU-A": (6, 0)})
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)

    await send(world.db, awb, "PKD", 23)  # arrives late
    await send(world.db, awb, "DL", 26)
    await ShipmentStockService(world.db).reconcile(shipment_id)
    await sweep(_TestSessionLocal)

    assert await world.balance("SKU-A") == 100
    assert await count(world, ImsShipmentMovement) == 0
    assert await world.status(shipment_id) == ("return_confirmed", "received_without_deduction")


async def test_received_parcel_is_closed_to_the_other_staff_actions(world: World):
    shipment_id, _, order_id = await returned_parcel(world)
    await receive(world, shipment_id, {"SKU-A": (6, 0)})
    stock = ShipmentStockService(world.db, await world.user())
    item = (await stock._items_of_order(order_id))[0].id  # noqa: SLF001

    with pytest.raises(ConflictError, match="already been received"):
        await stock.confirm_contents(shipment_id, [{"order_item_id": item, "quantity": 1}])
    with pytest.raises(ConflictError, match="already been received"):
        await ShipmentStockService(world.db, await world.user()).mark_handled_manually(
            shipment_id, "by hand")
    detail = await ShipmentStockService(world.db).detail(shipment_id)
    assert (detail["contents_locked"], detail["can_mark_manual"],
            detail["can_confirm_return"]) == (True, False, False)


async def test_a_manually_handled_return_can_still_be_received(world: World):
    order_id, rows = await world.order(("SKU-A", 2))
    shipment = Shipment(order_id=order_id, awb="NPMAN1", source_system="nimbuspost",
                        external_id="NPMAN1")
    world.db.add(shipment)
    await world.db.commit()
    shipment_id = shipment.id
    await travel(world, "NPMAN1", "IT", "RT-DL")
    await ShipmentStockService(world.db, await world.user()).mark_handled_manually(
        shipment_id, "stock corrected by hand")
    before = await stock_picture(world)

    await world.confirm(shipment_id, {rows["SKU-A"]: 2})
    await receive(world, shipment_id, {"SKU-A": (6, 0)})

    assert await stock_picture(world) == before


# ----------------------------------------------------------- with deduction
async def test_a_deducted_parcel_uses_the_deduction_receipt_only(world: World):
    shipment_id, awb, _ = await nimbus_parcel(world)
    await travel(world, awb, "PKD", "OFD", "RT-DL")
    block = await (await service(world)).shipment_block(shipment_id)
    assert block["has_deduction"] is True and block["can_receive"] is False

    with pytest.raises(ConflictError, match="against that deduction"):
        await (await service(world)).receive(
            shipment_id,
            [{"product_key": "x", "expected_quantity": 6, "sellable_quantity": 6,
              "damaged_quantity": 0}],
        )
    [movement] = await world.movements(shipment_id)
    await ShipmentStockService(world.db, await world.user()).confirm_return(
        shipment_id, [{"movement_id": movement.id, "sellable_quantity": 4, "damaged_quantity": 1}])
    assert await world.balance("SKU-A") == 98
    assert await count(world, ImsRtoReceipt) == 0


async def test_a_deducted_parcel_is_received_when_only_the_sync_saw_rto_delivered(world: World):
    shipment_id, awb, order_id = await nimbus_parcel(world)
    await travel(world, awb, "PKD", "OFD")
    fake = await synced(world, order_id, awb, [scan("RT-DL", 80)], "rto delivered")
    assert fake.tracked() == [awb] and await world.balance("SKU-A") == 94
    listed = await (await service(world)).list_returns(view="awaiting")
    assert listed["items"][0]["has_deduction"] is True

    [movement] = await world.movements(shipment_id)
    await ShipmentStockService(world.db, await world.user()).confirm_return(
        shipment_id, [{"movement_id": movement.id, "sellable_quantity": 6, "damaged_quantity": 0}])

    assert await world.balance("SKU-A") == 100
    assert (await (await service(world)).list_returns(view="awaiting"))["items"] == []


# ----------------------------------------------------- webhook / sync order
async def synced(w: World, order_id, awb: str, scans: list[dict], status: str) -> FakeNimbus:
    """Run the real importer for one existing parcel."""
    from app.models.order import Order

    number = (await w.db.get(Order, order_id)).order_number
    fake = FakeNimbus([record(number, awb, status, order_id=awb)], {awb: scans})
    result = await run(w, fake)
    assert result.stats.failed == 0, result.stats
    return fake


def twin(code: str, hours: float) -> dict:
    """The sync's version of the webhook scan `send(..., code, hours)`: same
    status text and the same second."""
    base = START + timedelta(hours=hours)
    text = {"OFD": "out for delivery", "RT-DL": "rto delivered", "PKD": "picked",
            "LT": "lost", "PP": "pending pickup"}[code]
    return {"timestamp": base.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "status": text,
            "status_code": code, "location": "Hub", "remark": text}


async def sources(w: World, shipment_id) -> list[str]:
    w.db.expire_all()
    rows = await w.db.execute(
        select(ShipmentEvent.source, ShipmentEvent.raw_payload).where(
            ShipmentEvent.shipment_id == shipment_id))
    return sorted(f"{s}:{(p or {}).get('status_code')}" for s, p in rows.all())


@pytest.mark.parametrize("order_of_arrival", ["sync first", "webhook first"])
async def test_both_arrival_orders_deduct_and_dispatch_exactly_once(
    world: World, order_of_arrival
):
    product = Product(title="P", source_system="manual", external_id="p-box")
    world.db.add(product)
    await world.db.flush()
    variant = ProductVariant(
        product_id=product.id, sku="SKU-A", title="A", source_system="manual",
        external_id="v-box", available_quantity=10, pack_size=1, packets_per_box=1)
    world.db.add(variant)
    await world.db.commit()
    variant_id = variant.id
    shipment_id, awb, order_id = await nimbus_parcel(world)
    await send(world.db, awb, "PP", 24)
    scans = [twin("PP", 24), twin("PKD", 48)]

    if order_of_arrival == "sync first":
        await synced(world, order_id, awb, scans, "in transit")
        assert await world.balance("SKU-A") == 100  # the sync alone moves no stock
        for _ in range(3):  # the webhook, then replays
            await send(world.db, awb, "PKD", 48)
    else:
        for _ in range(3):
            await send(world.db, awb, "PKD", 48)
        await synced(world, order_id, awb, scans, "in transit")
    await ShipmentStockService(world.db).reconcile(shipment_id)
    await sweep(_TestSessionLocal)

    stored = await sources(world, shipment_id)
    assert stored.count("nimbuspost_webhook:PKD") == 1
    assert stored.count("nimbuspost_sync:PKD") == (1 if order_of_arrival == "sync first" else 0)
    assert await world.balance("SKU-A") == 94
    assert len(await world.movements(shipment_id)) == 1
    dispatches = await count(
        world, InventoryMovement, InventoryMovement.order_id == order_id,
        InventoryMovement.movement_type == InventoryMovementType.DISPATCH)
    assert dispatches == 1
    assert (await world.db.get(ProductVariant, variant_id, populate_existing=True)
            ).available_quantity == 8


async def test_lost_parcel_seen_by_both_paths_alerts_once(world: World):
    shipment_id, awb, order_id = await nimbus_parcel(world)
    await synced(world, order_id, awb, [twin("LT", 30)], "in transit")
    await send(world.db, awb, "LT", 30)

    assert len(await sources(world, shipment_id)) == 2
    assert [a["awb"] for a in await damaged_or_lost(world.db)] == [awb]


# ------------------------------------------------------- OMS box restock
async def box_variant(w: World) -> uuid.UUID:
    product = Product(title="P", source_system="manual", external_id=uuid.uuid4().hex)
    w.db.add(product)
    await w.db.flush()
    variant = ProductVariant(
        product_id=product.id, sku="SKU-A", title="A", source_system="manual",
        external_id=uuid.uuid4().hex, available_quantity=10, pack_size=1, packets_per_box=1)
    w.db.add(variant)
    await w.db.commit()
    return variant.id


async def boxes(w: World, variant_id) -> int:
    return (await w.db.get(ProductVariant, variant_id, populate_existing=True)
            ).available_quantity


async def rto_of(w: World, shipment_id) -> RTO:
    return (await w.db.execute(
        select(RTO).where(RTO.shipment_id == shipment_id)
        .execution_options(populate_existing=True))).scalar_one()


async def test_nimbuspost_box_restock_needs_a_recorded_dispatch(world: World):
    variant_id = await box_variant(world)
    shipment_id, awb, _ = await nimbus_parcel(world)
    await travel(world, awb, "RT-DL")  # never seen leaving
    rto_id = (await rto_of(world, shipment_id)).id

    for extra in ({}, {"product_variant_id": variant_id, "accepted_quantity": 0,
                       "rejected_quantity": 0}):
        with pytest.raises(ConflictError, match="No OMS dispatch"):
            await RTOService(world.db).verify_warehouse_receipt(
                rto_id, actor=await world.user(), **extra)

    assert await boxes(world, variant_id) == 10
    assert (await rto_of(world, shipment_id)).restock_status == (
        RTORestockStatus.AWAITING_VERIFICATION)


async def test_nimbuspost_box_restock_still_works_after_a_dispatch(world: World):
    variant_id = await box_variant(world)
    shipment_id, awb, _ = await nimbus_parcel(world)
    await travel(world, awb, "PKD", "RT-DL")
    assert await boxes(world, variant_id) == 8

    await RTOService(world.db).verify_warehouse_receipt(
        (await rto_of(world, shipment_id)).id, actor=await world.user())

    assert await boxes(world, variant_id) == 10


# ------------------------------------------------------ Shiprocket regressions
async def test_shiprocket_parcels_cannot_use_the_new_receipt(world: World, monkeypatch):
    switch_off(monkeypatch)
    shipment_id, awb = await world.parcel("SKU-A", 2)
    await world.travel(awb, "PICKED UP", "RTO DELIVERED")

    assert await (await service(world)).shipment_block(shipment_id) == {"applicable": False}
    with pytest.raises(ValidationError, match="Only NimbusPost"):
        await (await service(world)).receive(
            shipment_id,
            [{"product_key": "x", "expected_quantity": 6, "sellable_quantity": 6,
              "damaged_quantity": 0}],
        )
    assert (await (await service(world)).list_returns(view="awaiting"))["items"] == []


async def test_shiprocket_receipt_rules_are_unchanged(world: World):
    shipment_id, awb = await world.parcel("SKU-A", 2)
    await world.travel(awb, "PICKED UP", "OUT FOR DELIVERY")
    world.db.add(ShipmentEvent(
        shipment_id=shipment_id, status="RTO DELIVERED", source="shiprocket_history",
        event_timestamp=START + timedelta(hours=60)))
    await world.db.commit()
    [movement] = await world.movements(shipment_id)
    lines = [{"movement_id": movement.id, "sellable_quantity": 6, "damaged_quantity": 0}]
    stock = ShipmentStockService(world.db, await world.user())

    # Imported history is still not enough to receive a Shiprocket return.
    with pytest.raises(ConflictError, match="has not reported RTO Delivered"):
        await stock.confirm_return(shipment_id, lines)
    await world.webhook(awb, "RTO DELIVERED", 70)
    await ShipmentStockService(world.db, await world.user()).confirm_return(shipment_id, lines)
    assert await world.balance("SKU-A") == 100


async def test_shiprocket_box_restock_behaves_as_before(world: World):
    """Preserved on request: Shiprocket still restocks even with no dispatch."""
    variant_id = await box_variant(world)
    shipment_id, awb = await world.parcel("SKU-A", 2)
    await world.webhook(awb, "RTO DELIVERED", 30)

    await RTOService(world.db).verify_warehouse_receipt(
        (await rto_of(world, shipment_id)).id, actor=await world.user())

    assert await boxes(world, variant_id) == 12


# ------------------------------------------------------------------ API
async def test_api_permissions_and_confirmations(
    db_session, client, make_authenticated_client, world: World
):
    shipment_id, _, _ = await returned_parcel(world)
    lines = await receipt_lines(world, shipment_id, {"SKU-A": (3, 2)})
    path = f"{URL}/shipments/{shipment_id}/rto-receipt"
    body = {"lines": lines, "physically_received": True, "notes": None}
    assert (await client.get(f"{URL}/rto-returns")).status_code == 401
    assert (await client.post(path, json=body)).status_code == 401

    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="r@x.com")
    assert (await reader.get(f"{URL}/rto-returns")).json()["data"]["total_items"] == 1
    detail = (await reader.get(f"{URL}/shipments/{shipment_id}")).json()["data"]
    assert detail["rto"]["can_receive"] is True
    assert (await reader.post(path, json=body)).status_code == 403

    writer = await make_authenticated_client(
        db_session, permission_codes=["ims.read", "ims.stock.write"], email="w@x.com")
    assert (await writer.post(path, json={**body, "physically_received": False})
            ).status_code == 422
    before = await stock_picture(world)
    made = await writer.post(path, json=body)
    assert made.status_code == 200, made.text
    assert await stock_picture(world) == before
    assert (await writer.post(path, json=body)).status_code == 409
    receipt_id = made.json()["data"]["receipt_id"]
    reconcile = f"{URL}/rto-receipts/{receipt_id}/reconcile"
    choice = {"decision": "still_in_stock", "note": "checked", "confirmed": True}
    # Recording a receipt does not give the right to change stock.
    assert (await writer.post(reconcile, json=choice)).status_code == 403
    assert await stock_picture(world) == before

    manager = await make_authenticated_client(
        db_session, permission_codes=["ims.read", "ims.manage"], email="m@x.com")
    for bad in (
        {k: v for k, v in choice.items() if k != "decision"},
        {**choice, "decision": "auto"},
        {**choice, "confirmed": False},
        {**choice, "note": "x"},
    ):
        assert (await manager.post(reconcile, json=bad)).status_code == 422
    assert await stock_picture(world) == before
    assert (await manager.post(reconcile, json=choice)).status_code == 200
    assert (await manager.post(reconcile, json=choice)).status_code == 409
    assert await world.balance("SKU-A") == 97
    done = (await reader.get(f"{URL}/rto-returns?view=reconciled")).json()["data"]
    assert [i["decision"] for i in done["items"]] == ["still_in_stock"]


# ------------------------------------------------------------------ reports
def table(sheet, first: str) -> list[dict]:
    values = list(sheet.iter_rows(values_only=True))
    start = next(i for i, r in enumerate(values) if r[0] == first)
    out = []
    for row in values[start + 1:]:
        if row[0] is None:
            break
        out.append(dict(zip(values[start], row, strict=True)))
    return out


async def test_report_and_excel_totals(world: World):
    """One of everything: unreconciled, reconciled, deducted and still awaiting."""
    a, awb_a, _ = await returned_parcel(world)  # 6: 3 / 2 / 1, unreconciled
    await receive(world, a, {"SKU-A": (3, 2)})
    b, awb_b, _ = await returned_parcel(world)  # 6: 6 / 0 / 0, reconciled
    receipt = await receive(world, b, {"SKU-A": (6, 0)})
    await (await service(world)).reconcile(
        uuid.UUID(receipt["receipt_id"]), "already_removed", "left before the count")
    c, awb_c, _ = await nimbus_parcel(world)  # 6 deducted: 4 / 1 / 1
    await travel(world, awb_c, "PKD", "OFD", "RT-DL")
    [movement] = await world.movements(c)
    await ShipmentStockService(world.db, await world.user()).confirm_return(
        c, [{"movement_id": movement.id, "sellable_quantity": 4, "damaged_quantity": 1}])
    _, awb_d, _ = await returned_parcel(world)  # 6 awaiting
    world.db.expire_all()

    data = await DeliveredProducts(world.db).build(
        date_from=START.date(), date_to=ist_today(), full=True)

    rto = data["rto"]
    [total] = rto["units"]
    assert total == {
        "unit": "Bottle", "received": 16, "sellable": 13, "damaged": 3, "missing": 2,
        "awaiting": 6, "unreconciled": 6,
    }
    s = rto["shipments"]
    assert (s["received"], s["received_unreconciled"], s["awaiting_receipt"], s["parcels"]) == (
        3, 1, 1, 4)
    orders = {o["awb"]: o for o in rto["orders"]}
    assert len(orders) == len(rto["orders"]) == 4  # no parcel in two states
    assert {k: (o["sellable"], o["damaged"], o["missing"], o["stock"])
            for k, o in orders.items()} == {
        awb_a: (3, 2, 1, "Awaiting stock reconciliation"),
        awb_b: (6, 0, 0, "Reconciled: was already removed from stock"),
        awb_c: (4, 1, 1, "Sellable units restored by the receipt"),
        awb_d: (None, None, None, None),
    }

    book = load_workbook(BytesIO(rto_xlsx(data)))
    rows = table(book["RTO Products"], "Category")
    columns = {
        "Sellable RTO": "sellable", "Damaged RTO": "damaged", "Missing": "missing",
        "Awaiting receipt (units)": "awaiting", "Not yet reconciled (units)": "unreconciled",
    }
    overall = [r for r in rows if r["Product"] == "Overall total"]
    detail = [r for r in rows if r["Product"] != "Overall total"]
    for column, key in columns.items():
        assert sum(r[column] for r in overall) == total[key], column
        assert sum(r[column] or 0 for r in detail) == total[key], column
    skus = table(book["SKU Breakdown"], "Category")
    for column, key in (("Sellable", "sellable"), ("Damaged", "damaged"),
                        ("Missing", "missing"), ("Not yet reconciled (units)", "unreconciled")):
        assert sum(r[column] or 0 for r in skus) == total[key], column
    listed = table(book["RTO Orders"], "RTO status")
    assert {r["AWB"] for r in listed} == {awb_a, awb_b, awb_c, awb_d}
    assert sum(r["Sellable"] or 0 for r in listed) == total["sellable"]
    assert sum(r["Missing"] or 0 for r in listed) == total["missing"]


async def test_paused_report_does_not_call_a_received_parcel_awaiting(world: World):
    shipment_id, _, _ = await returned_parcel(world)
    first = await DeliveryReport(world.db).build(date_from=START.date(), date_to=ist_today())
    await receive(world, shipment_id, {"SKU-A": (6, 0)})
    world.db.expire_all()

    after = await DeliveryReport(world.db).build(date_from=START.date(), date_to=ist_today())

    assert first["shipments"]["awaiting_receipt"] == 1
    assert (after["shipments"]["awaiting_receipt"],
            after["shipments"]["rto_received_without_deduction"]) == (0, 1)
    load_workbook(BytesIO(to_xlsx(after)))


async def test_a_reconciled_return_is_labelled_in_history_and_export_filters_apply(world: World):
    from app.services import ims_reports
    from app.services.ims_service import IMSService

    shipment_id, _, _ = await returned_parcel(world)
    receipt = await receive(world, shipment_id, {"SKU-A": (3, 2)})
    await (await service(world)).reconcile(
        uuid.UUID(receipt["receipt_id"]), "still_in_stock", "checked the count sheet"
    )
    ims = IMSService(world.db, await world.user())
    rows = (await ims.list_ledger(page_size=100))["items"]
    labelled = [r for r in rows if r["shipment"] and r["shipment"].get("reconciliation")]
    assert labelled and all(r["shipment"]["order_number"] for r in labelled)
    assert all(r["shipment"]["awb"] for r in labelled)

    kind = labelled[0]["movement_type"]
    report = await ims_reports.build_report(ims, "inventory_history", movement_type=kind)
    types = {row[1] for row in report["rows"]}
    assert types and all("RTO return reconciliation" in t for t in types)
    reference = labelled[0]["reference_no"]
    only = await ims_reports.build_report(ims, "inventory_history", reference_no=reference)
    assert {row[9] for row in only["rows"]} == {reference}
