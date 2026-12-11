"""Delivered & RTO Report: SKU-wise warehouse 402 deliveries and returns.

Deliveries and returns are produced through the real Shiprocket / NimbusPost
webhook services and the real staff return receipt, then read back.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from io import BytesIO

import pytest
from app.core.config import settings
from app.core.exceptions import ConflictError, ValidationError
from app.core.timezone import ist_today
from app.models.enums import ShipmentStatus
from app.models.ims import ImsBalance, ImsLedger
from app.models.ims_shipment_stock import ImsShipmentMovement, ImsShipmentReturnLine
from app.models.shipment import Shipment, ShipmentEvent
from app.services.ims_delivery_report import (
    DeliveryReport,
    attribute_return,
    courier_event_ist,
    resolve_range,
    to_xlsx,
)
from app.services.ims_service import IMSService
from app.services.ims_shipment_stock_service import ShipmentStockService
from app.services.shiprocket_webhook_service import ShiprocketWebhookService
from openpyxl import load_workbook
from sqlalchemy import func, select, update

from tests.ims_shipment_stock_helpers import START, World, activate, hold_automatic_rto
from tests.test_ims_shipment_stock_nimbuspost import send as nimbus_send

OFD = "OUT FOR DELIVERY"
URL = "/api/v1/ims/delivery-report"
# Courier events sit a few days after the start; D is a whole day inside that.
D = (START + timedelta(days=3)).date()


def at(day: date, clock: str = "12:00:00") -> str:
    """A Shiprocket time: IST wall clock, no zone."""
    return f"{day.isoformat()} {clock}"


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)


@pytest.fixture
async def world(db_session) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=500, other_stock=50)
    await w.item("SKU-B", stock=500, other_stock=50)
    await w.approve("SKU-A", ("SKU-A", 1))
    await w.approve("SKU-B", ("SKU-B", 3), unit="Bottle")
    return w


async def event(w: World, awb: str, status: str, when: str) -> None:
    await ShiprocketWebhookService(w.db).apply_tracking_webhook(
        {"awb": awb, "current_status": status, "current_timestamp": when}
    )


async def dispatch(w: World, awb: str, day: date = D) -> None:
    """Picked up and Out for Delivery before the delivery day's events."""
    await event(w, awb, "PICKED UP", at(day - timedelta(days=1), "09:00:00"))
    await event(w, awb, OFD, at(day - timedelta(days=1), "18:00:00"))


async def multi_parcel(w: World, **quantities: int) -> tuple[uuid.UUID, str]:
    lines = [(sku.replace("_", "-"), n) for sku, n in quantities.items()]
    order_id, rows = await w.order(*lines)
    shipment_id, awb = await w.shipment(order_id)
    await w.confirm(shipment_id, {rows[sku]: n for sku, n in lines})
    return shipment_id, awb


async def receive(w: World, shipment_id, **by_sku: tuple[int, int]) -> None:
    """by_sku: SKU -> (sellable, damaged) for the product that SKU maps to."""
    moves = {m.sku_breakdown[0]["sku"]: m for m in await w.movements(shipment_id)}
    await ShipmentStockService(w.db, await w.user()).confirm_return(
        shipment_id,
        [
            {
                "movement_id": moves[sku.replace("_", "-")].id,
                "sellable_quantity": sellable,
                "damaged_quantity": damaged,
            }
            for sku, (sellable, damaged) in by_sku.items()
        ],
    )


async def report(w: World, start: date | None = D, end: date | None = None, **kw) -> dict:
    return await DeliveryReport(w.db).build(date_from=start, date_to=end or ist_today(), **kw)


def by_sku(data: dict) -> dict[str, dict]:
    return {r["sku"]: r for r in data["rows"]}


def figures(row: dict) -> tuple[int, int, int, int, int]:
    return (
        row["delivered"], row["rto_sellable"], row["rto_damaged"], row["rto_missing"],
        row["net_delivered"],
    )


async def ledger_snapshot(w: World) -> tuple:
    rows = (await w.db.execute(select(func.count(), func.sum(ImsLedger.quantity_delta)))).one()
    balances = await w.db.scalar(select(func.sum(ImsBalance.quantity)))
    moves = await w.db.scalar(select(func.count()).select_from(ImsShipmentMovement))
    return (*rows, balances, moves)


# ------------------------------------------------------------------ delivered
async def test_one_sku_delivered_counts_confirmed_awb_units(world: World):
    shipment_id, awb = await world.parcel(quantity=4)  # 4 units, not "1 per order"
    await dispatch(world, awb)
    await event(world, awb, "DELIVERED", at(D))
    before = await ledger_snapshot(world)

    data = await report(world, include_audit=True)

    [row] = data["rows"]
    assert (row["sku"], row["unit"], row["warehouse_code"]) == ("SKU-A", "Bottle", "402")
    assert row["product"]
    assert figures(row) == (4, 0, 0, 0, 4)
    assert row["delivered_packs"] == 4
    assert data["units"][0]["delivered"] == 4
    assert data["shipments"]["delivered_counted"] == 1
    assert data["daily"] == [{**data["daily"][0], "date": D.isoformat(), "delivered": 4}]
    [line] = data["audit"]
    assert (line["awb"], line["delivered"], line["counted"]) == (awb, 4, True)
    assert line["order_number"].startswith("#")
    [rec] = data["reconciliation"]["rows"]
    assert (rec["delivered"], rec["ledger_delivered_deductions"], rec["matched"]) == (4, 4, True)
    assert data["reconciliation"]["mismatches"] == 0
    # Reading the report writes nothing and creates no movement for Delivered.
    assert await ledger_snapshot(world) == before
    assert len(await world.movements(shipment_id)) == 1


async def test_multiple_skus_in_one_awb_are_separate_rows_in_approved_units(world: World):
    _, awb = await multi_parcel(world, SKU_A=2, SKU_B=5)
    await dispatch(world, awb)
    await event(world, awb, "DELIVERED", at(D))

    data = await report(world)

    rows = by_sku(data)
    assert set(rows) == {"SKU-A", "SKU-B"}
    assert rows["SKU-A"]["delivered"] == 2
    assert (rows["SKU-B"]["delivered"], rows["SKU-B"]["delivered_packs"]) == (15, 5)  # x3
    assert data["units"][0]["delivered"] == 17
    assert data["shipments"]["delivered_counted"] == 1


async def test_multiple_awbs_for_one_order_each_count_their_own_contents(world: World):
    order_id, rows = await world.order(("SKU-A", 10))
    first_id, first = await world.shipment(order_id)
    second_id, second = await world.shipment(order_id)
    await world.confirm(first_id, {rows["SKU-A"]: 3})
    await world.confirm(second_id, {rows["SKU-A"]: 7})
    await dispatch(world, first)
    await dispatch(world, second)
    await event(world, first, "DELIVERED", at(D))

    data = await report(world)
    assert by_sku(data)["SKU-A"]["delivered"] == 3  # the other AWB is not delivered

    await event(world, second, "DELIVERED", at(D, "13:00:00"))
    data = await report(world)
    assert by_sku(data)["SKU-A"]["delivered"] == 10
    assert data["shipments"]["delivered_counted"] == 2


async def test_duplicate_and_repeated_delivered_webhooks_count_once(world: World):
    _, awb = await world.parcel(quantity=2)
    await dispatch(world, awb)
    for when in (at(D), at(D), at(D, "12:05:00"), at(D + timedelta(days=1))):
        await event(world, awb, "DELIVERED", when)

    data = await report(world)
    assert by_sku(data)["SKU-A"]["delivered"] == 2
    assert [d["date"] for d in data["daily"]] == [D.isoformat()]
    # A repeat on a later day never moves the delivery into that day.
    later = await report(world, D + timedelta(days=1))
    assert later["rows"] == [] and later["shipments"]["delivered_counted"] == 0


async def test_out_for_delivery_alone_is_not_delivered(world: World):
    _, awb = await world.parcel(quantity=2)
    await dispatch(world, awb)
    assert await world.balance("SKU-A") == 498  # deducted...

    data = await report(world, D - timedelta(days=2))

    assert data["rows"] == [] and data["units"] == []  # ...but not delivered
    assert data["shipments"]["delivered_counted"] == 0
    [rec] = data["reconciliation"]["rows"]
    # The ledger view still shows the deduction, dated today, as not delivered.
    assert (rec["delivered"], rec["ledger_deducted_in_range"], rec["matched"]) == (0, 2, True)


async def test_delivered_without_a_deduction_counts_only_verified_contents(world: World):
    # Contents never confirmed (a hand-linked AWB, so not taken from the
    # order either): not verifiable.
    _, unconfirmed = await world.parcel(quantity=2, confirm=False, linked_by_hand=True)
    await dispatch(world, unconfirmed)
    await event(world, unconfirmed, "DELIVERED", at(D))
    # No pickup scan, but staff confirmed the contents: verified.
    _, no_ofd = await world.parcel(quantity=3)
    await event(world, no_ofd, "IN TRANSIT", at(D - timedelta(days=1)))
    await event(world, no_ofd, "DELIVERED", at(D))
    # Unmapped SKU.
    await world.item("SKU-X", stock=10)
    _, unmapped = await world.parcel("SKU-X", 1)
    await dispatch(world, unmapped)
    await event(world, unmapped, "DELIVERED", at(D))
    before = await ledger_snapshot(world)

    data = await report(world, include_audit=True)

    [row] = data["rows"]
    assert (row["sku"], row["delivered"], row["delivered_no_deduction"]) == ("SKU-A", 3, 3)
    s = data["shipments"]
    assert (s["delivered_counted"], s["delivered_without_deduction"]) == (1, 1)
    assert s["delivered_incomplete"] == 2
    assert {i["code"] for i in data["incomplete"]} == {
        "contents_unconfirmed", "sku_not_approved"}
    counted = [a for a in data["audit"] if a["counted"]]
    assert [(a["awb"], a["deduction"], a["basis"]) for a in counted] == [
        (no_ofd, "Missing", "Staff-confirmed contents, no deduction")]
    rest = [a for a in data["audit"] if not a["counted"]]
    assert {a["awb"] for a in rest} == {unconfirmed, unmapped}
    assert all(a["delivered"] is None and a["sku"] is None for a in rest)
    [rec] = data["reconciliation"]["rows"]
    assert (rec["delivered"], rec["delivered_without_deduction"], rec["matched"]) == (0, 3, True)
    assert await ledger_snapshot(world) == before  # nothing back-filled


async def test_deliveries_while_automation_is_off_are_kept_and_marked(world: World, monkeypatch):
    _, awb = await world.parcel(quantity=2)
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_ENABLED", False)
    await dispatch(world, awb)
    await event(world, awb, "DELIVERED", at(D))

    data = await report(world)

    assert data["automation"]["active"] is False
    assert (data["rows"][0]["delivered"], data["rows"][0]["delivered_no_deduction"]) == (2, 2)
    assert await world.balance("SKU-A") == 500  # no stock moved


async def test_manual_events_never_count_and_undated_statuses_are_reported(world: World):
    shipment_id, awb = await world.parcel(quantity=2)
    await dispatch(world, awb)
    world.db.add(
        ShipmentEvent(
            shipment_id=shipment_id, status="DELIVERED", source="manual",
            event_timestamp=datetime.combine(D, datetime.min.time(), UTC),
        )
    )
    shipment = await world.db.get(Shipment, shipment_id)
    shipment.current_status = ShipmentStatus.DELIVERED
    await world.db.commit()

    data = await report(world)

    assert data["rows"] == []
    assert data["warnings"]["delivered_undated"] == 1


# ------------------------------------------------------------------------ RTO
async def test_courier_rto_delivered_is_not_a_physical_receipt(world: World):
    _, awb = await world.parcel(quantity=5)
    await dispatch(world, awb)
    await event(world, awb, "RTO DELIVERED", at(D))

    data = await report(world)

    [row] = data["rows"]
    assert figures(row) == (0, 0, 0, 0, 0)
    assert (row["rto_received"], row["awaiting_receipt"]) == (0, 5)
    assert data["shipments"] == {
        **data["shipments"], "courier_rto_delivered": 1, "awaiting_receipt": 1, "rto_received": 0}


async def test_rto_physically_received_is_dated_by_the_receipt(world: World):
    shipment_id, awb = await world.parcel(quantity=5)
    await dispatch(world, awb)
    await event(world, awb, "RTO DELIVERED", at(D))
    await receive(world, shipment_id, SKU_A=(5, 0))
    today = ist_today()

    data = await report(world, today, today)

    [row] = data["rows"]
    assert figures(row) == (0, 5, 0, 0, -5)
    assert row["rto_received"] == 5 and row["awaiting_receipt"] == 0
    assert data["shipments"]["rto_received"] == 1
    [rec] = data["reconciliation"]["rows"]
    assert (rec["rto_sellable"], rec["ledger_rto_restorations"]) == (5, 5)
    assert (rec["ledger_restored_in_range"], rec["matched"]) == (5, True)
    # The courier's RTO day is before the receipt: nothing is "received" then,
    # and the parcel is no longer awaiting.
    courier_day = await report(world, D, D)
    assert courier_day["rows"] == []
    assert courier_day["shipments"]["courier_rto_delivered"] == 1


async def test_partial_and_damaged_return_are_shown_separately(world: World):
    shipment_id, awb = await world.parcel(quantity=10)
    await dispatch(world, awb)
    await event(world, awb, "RTO DELIVERED", at(D))
    await receive(world, shipment_id, SKU_A=(6, 3))  # 1 never arrived

    data = await report(world)

    [row] = data["rows"]
    assert figures(row) == (0, 6, 3, 1, -9)
    assert row["rto_received"] == 9
    assert await world.balance("SKU-A") == 496  # only sellable came back


async def test_wholly_damaged_return_has_no_restoration_and_still_reconciles(world: World):
    shipment_id, awb = await world.parcel(quantity=2)
    await dispatch(world, awb)
    await event(world, awb, "RTO DELIVERED", at(D))
    await receive(world, shipment_id, SKU_A=(0, 2))

    data = await report(world)

    assert figures(data["rows"][0]) == (0, 0, 2, 0, -2)
    assert data["reconciliation"]["mismatches"] == 0
    assert await world.movements(shipment_id, "restoration") == []


async def test_duplicate_return_confirmation_is_refused_and_counted_once(world: World):
    shipment_id, awb = await world.parcel(quantity=3)
    await dispatch(world, awb)
    await event(world, awb, "RTO DELIVERED", at(D))
    await receive(world, shipment_id, SKU_A=(3, 0))
    with pytest.raises(ConflictError, match="already been confirmed"):
        await receive(world, shipment_id, SKU_A=(3, 0))
    await event(world, awb, "RTO DELIVERED", at(D, "15:00:00"))

    data = await report(world)

    assert data["units"][0]["rto_sellable"] == 3
    assert data["shipments"]["rto_received"] == 1


async def test_net_delivered_is_delivered_minus_received_returns(world: World):
    _, kept = await world.parcel(quantity=10)
    await dispatch(world, kept)
    await event(world, kept, "DELIVERED", at(D))
    shipment_id, returned = await world.parcel(quantity=4)
    await dispatch(world, returned)
    await event(world, returned, "RTO DELIVERED", at(D))
    await receive(world, shipment_id, SKU_A=(2, 1))

    data = await report(world)

    assert figures(data["rows"][0]) == (10, 2, 1, 1, 7)


async def _pack_sizes(w: World) -> None:
    """Two SKUs that are pack sizes of ONE product, so one movement holds both."""
    await w.item("PACK-30", product="p-pack", stock=100)
    await w.item("PACK-60", product="p-pack")
    await w.approve("PACK-30", ("PACK-30", 1))
    await w.approve("PACK-60", ("PACK-30", 2))


async def test_a_partial_return_across_pack_sizes_is_never_split(world: World):
    await _pack_sizes(world)
    shipment_id, awb = await multi_parcel(world, PACK_30=2, PACK_60=3)  # 2 + 6 units
    await dispatch(world, awb)
    await event(world, awb, "RTO DELIVERED", at(D))
    assert set(by_sku(await report(world))) == {"PACK-30", "PACK-60"}  # awaiting is known
    [move] = await world.movements(shipment_id)
    await ShipmentStockService(world.db, await world.user()).confirm_return(
        shipment_id, [{"movement_id": move.id, "sellable_quantity": 5, "damaged_quantity": 1}]
    )

    data = await report(world)

    [row] = data["rows"]
    assert (row["sku"], row["sku_attributed"]) == ("PACK-30 + PACK-60", False)
    assert figures(row) == (0, 5, 1, 2, -6)
    assert row["delivered_packs"] is None and row["units_per_pack"] == []
    assert data["warnings"]["unattributed_returns"] == 1
    assert data["reconciliation"]["mismatches"] == 0


async def test_a_complete_return_across_pack_sizes_is_known_per_sku(world: World):
    await _pack_sizes(world)
    shipment_id, awb = await multi_parcel(world, PACK_30=2, PACK_60=3)
    await dispatch(world, awb)
    await event(world, awb, "RTO DELIVERED", at(D))
    [move] = await world.movements(shipment_id)
    await ShipmentStockService(world.db, await world.user()).confirm_return(
        shipment_id, [{"movement_id": move.id, "sellable_quantity": 8, "damaged_quantity": 0}]
    )

    rows = by_sku(await report(world))

    assert (rows["PACK-30"]["rto_sellable"], rows["PACK-60"]["rto_sellable"]) == (2, 6)


async def test_different_counting_units_are_totalled_separately(world: World):
    await world.item("JAR-1", stock=20)
    await world.approve("JAR-1", ("JAR-1", 1), unit="Jar")
    _, awb = await multi_parcel(world, SKU_A=2, JAR_1=3)
    await dispatch(world, awb)
    await event(world, awb, "DELIVERED", at(D))

    data = await report(world)

    assert {u["unit"]: u["delivered"] for u in data["units"]} == {"Bottle": 2, "Jar": 3}


def test_attribution_never_guesses_a_split():
    two = [{"sku": "A", "units": 2}, {"sku": "B", "units": 6}]
    assert attribute_return(two, 0, 0, 8) == [(("A",), 0, 0, 2), (("B",), 0, 0, 6)]
    assert attribute_return(two, 7, 0, 1) == [(("A", "B"), 7, 0, 1)]
    assert attribute_return([{"sku": "A", "units": 2}], 1, 1, 0) == [(("A",), 1, 1, 0)]


# ------------------------------------------------------------ parent products
FIELDS = (
    "delivered", "rto_sellable", "rto_damaged", "rto_missing", "rto_received",
    "net_delivered", "awaiting_receipt",
)


def products_by_sku(data: dict) -> dict[tuple[str, ...], dict]:
    return {tuple(p["skus"]): p for p in data["products"]}


def assert_products_add_up(data: dict) -> None:
    """Every product is exactly its SKU rows; products make up the unit totals;
    and each product agrees with the separately computed ledger reconciliation."""
    grouped: dict[tuple, list[dict]] = {}
    for row in data["rows"]:
        grouped.setdefault((row["product_key"], row["unit"]), []).append(row)
    keys = [(p["product_key"], p["unit"]) for p in data["products"]]
    assert len(keys) == len(set(keys)) and set(keys) == set(grouped)
    for product in data["products"]:
        rows = grouped[(product["product_key"], product["unit"])]
        for field in (*FIELDS, "delivered_no_deduction"):
            assert product[field] == sum(r[field] for r in rows), (product["product"], field)
        assert product["skus"] == sorted({s for r in rows for s in r["sku"].split(" + ")})
    for total in data["units"]:
        for field in FIELDS:
            assert total[field] == sum(
                p[field] for p in data["products"] if p["unit"] == total["unit"]
            ), field
    ledger = {(r["product"], r["unit"]): r for r in data["reconciliation"]["rows"]}
    for product in data["products"]:
        if product["delivered"] or product["rto_sellable"]:
            rec = ledger[(product["product"], product["unit"])]
            assert (rec["delivered"], rec["delivered_without_deduction"]) == (
                product["delivered"] - product["delivered_no_deduction"],
                product["delivered_no_deduction"])
            assert rec["rto_sellable"] == product["rto_sellable"]


async def _kit(w: World) -> None:
    """KIT = 1 unit of SKU-A's product + 2 units of SKU-B's product."""
    await w.approve("KIT", ("SKU-A", 1), ("SKU-B", 2))


async def test_pack_sizes_are_combined_under_their_parent_product(world: World):
    await _pack_sizes(world)
    _, awb = await multi_parcel(world, PACK_30=2, PACK_60=3)  # 2 + 6 units
    await dispatch(world, awb)
    await event(world, awb, "DELIVERED", at(D))

    data = await report(world)

    [product] = data["products"]
    assert (product["delivered"], product["net_delivered"], product["unit"]) == (8, 8, "Bottle")
    assert product["skus"] == ["PACK-30", "PACK-60"]
    assert product["packs"] == [
        {"sku": "PACK-30", "units_per_pack": [1], "delivered_packs": 2,
         "awaiting_packs": 0, "kit_component": False},
        {"sku": "PACK-60", "units_per_pack": [2], "delivered_packs": 3,
         "awaiting_packs": 0, "kit_component": False},
    ]
    assert not product["kit_component"] and product["warehouse_code"] == "402"
    assert [r["delivered"] for r in data["rows"]] == [2, 6]
    assert {r["product_key"] for r in data["rows"]} == {product["product_key"]}
    assert_products_add_up(data)


async def test_a_kit_goes_to_its_components_without_double_counting(world: World):
    await _kit(world)
    _, awb = await world.parcel("KIT", 2)
    await dispatch(world, awb)
    await event(world, awb, "DELIVERED", at(D))

    data = await report(world)

    # Two component products, no separate "kit" product.
    assert len(data["products"]) == 2 and len(data["rows"]) == 2
    assert sorted(p["delivered"] for p in data["products"]) == [2, 4]
    assert data["units"][0]["delivered"] == 6  # not 2 packs, not 12
    for product in data["products"]:
        assert product["skus"] == ["KIT"] and product["kit_component"]
        [pack] = product["packs"]
        assert (pack["delivered_packs"], pack["kit_component"]) == (2, True)
    assert sorted(p["packs"][0]["units_per_pack"][0] for p in data["products"]) == [1, 2]
    assert data["shipments"]["delivered_counted"] == 1
    assert_products_add_up(data)


async def test_kit_and_single_sku_of_one_product_add_up_across_returns(world: World):
    await _kit(world)
    _, single = await world.parcel("SKU-A", 5)
    await dispatch(world, single)
    await event(world, single, "DELIVERED", at(D))
    _, kit = await world.parcel("KIT", 3)
    await dispatch(world, kit)
    await event(world, kit, "DELIVERED", at(D))
    shipment_id, returned = await world.parcel("KIT", 2)
    await dispatch(world, returned)
    await event(world, returned, "RTO DELIVERED", at(D))
    moves = sorted(await world.movements(shipment_id), key=lambda m: m.quantity)
    await ShipmentStockService(world.db, await world.user()).confirm_return(
        shipment_id,
        [
            {"movement_id": moves[0].id, "sellable_quantity": 2, "damaged_quantity": 0},
            {"movement_id": moves[1].id, "sellable_quantity": 1, "damaged_quantity": 2},
        ],
    )
    _, waiting = await world.parcel("KIT", 1)
    await dispatch(world, waiting)
    await event(world, waiting, "RTO DELIVERED", at(D))

    data = await report(world)

    products = {tuple(p["skus"]): p for p in data["products"]}
    a, b = products[("KIT", "SKU-A")], products[("KIT",)]
    assert [a[f] for f in FIELDS] == [8, 2, 0, 0, 2, 6, 1]
    assert [b[f] for f in FIELDS] == [6, 1, 2, 1, 3, 3, 2]
    assert [data["units"][0][f] for f in FIELDS] == [14, 3, 2, 1, 5, 9, 3]
    assert [(p["sku"], p["delivered_packs"], p["awaiting_packs"], p["kit_component"])
            for p in a["packs"]] == [("KIT", 3, 1, True), ("SKU-A", 5, 0, False)]
    assert_products_add_up(data)


async def test_a_sku_remapped_between_shipments_is_not_a_kit(world: World):
    _, first = await world.parcel("SKU-A", 2)
    await dispatch(world, first)
    await event(world, first, "DELIVERED", at(D))
    await world.approve("SKU-A", ("SKU-B", 1))  # remapped to another product
    _, second = await world.parcel("SKU-A", 3)
    await dispatch(world, second)
    await event(world, second, "DELIVERED", at(D))

    data = await report(world)

    # Each delivery stays with the product it was actually deducted from.
    assert sorted(p["delivered"] for p in data["products"]) == [2, 3]
    assert not any(p["kit_component"] for p in data["products"])
    assert_products_add_up(data)


async def test_unsplit_pack_returns_still_belong_to_their_product(world: World):
    await _pack_sizes(world)
    shipment_id, awb = await multi_parcel(world, PACK_30=2, PACK_60=3)
    await dispatch(world, awb)
    await event(world, awb, "RTO DELIVERED", at(D))
    [move] = await world.movements(shipment_id)
    await ShipmentStockService(world.db, await world.user()).confirm_return(
        shipment_id, [{"movement_id": move.id, "sellable_quantity": 5, "damaged_quantity": 1}]
    )
    _, kept = await world.parcel("PACK-60", 4)
    await dispatch(world, kept)
    await event(world, kept, "DELIVERED", at(D))

    data = await report(world)

    [product] = data["products"]
    assert [product[f] for f in FIELDS] == [8, 5, 1, 2, 6, 2, 0]
    assert product["unsplit_returns"] and product["skus"] == ["PACK-30", "PACK-60"]
    assert [r["sku"] for r in data["rows"]] == ["PACK-60", "PACK-30 + PACK-60"]
    assert_products_add_up(data)


# ---------------------------------------------------------------- dates (IST)
async def test_date_range_boundaries_follow_the_ist_day(world: World):
    _, late = await world.parcel(quantity=1)
    _, early = await world.parcel(quantity=2)
    _, next_day = await world.parcel(quantity=4)
    for awb in (late, early, next_day):
        await dispatch(world, awb)
    await event(world, late, "DELIVERED", at(D, "23:59:59"))
    await event(world, early, "DELIVERED", at(D, "00:00:00"))
    await event(world, next_day, "DELIVERED", at(D + timedelta(days=1), "00:00:00"))

    async def delivered(start: date, end: date) -> int:
        data = await report(world, start, end)
        return sum(u["delivered"] for u in data["units"])

    assert await delivered(D, D) == 3
    assert await delivered(D + timedelta(days=1), D + timedelta(days=1)) == 4
    assert await delivered(D - timedelta(days=1), D - timedelta(days=1)) == 0
    assert await delivered(D, D + timedelta(days=1)) == 7


async def test_nimbuspost_utc_delivery_is_dated_in_ist(world: World):
    _, awb = await world.parcel(quantity=2)
    evening = (D - START.date()).days * 24 - START.hour  # midnight UTC of D, in hours
    base = evening - START.minute / 60 - START.second / 3600
    await nimbus_send(world.db, awb, "PKD", base - 20)
    await nimbus_send(world.db, awb, "OFD", base - 18)
    await nimbus_send(world.db, awb, "DL", base + 19)  # D 19:00 UTC = D+1 00:30 IST

    data = await report(world)

    assert [d["date"] for d in data["daily"]] == [(D + timedelta(days=1)).isoformat()]


async def test_return_receipt_boundary_follows_the_ist_day(world: World):
    shipment_id, awb = await world.parcel(quantity=2)
    await dispatch(world, awb)
    await event(world, awb, "RTO DELIVERED", at(D))
    await receive(world, shipment_id, SKU_A=(2, 0))
    # 18:30 UTC is midnight IST: the receipt belongs to the following day.
    instant = datetime(D.year, D.month, D.day, 18, 30, tzinfo=UTC)
    await world.db.execute(update(ImsShipmentReturnLine).values(confirmed_at=instant))
    await world.db.execute(
        update(ImsLedger)
        .where(ImsLedger.movement_type == "shipment_return_in")
        .values(occurred_at=instant)
    )
    await world.db.commit()

    assert (await report(world, D, D))["units"] == []  # nothing received on D
    after = await report(world, D + timedelta(days=1), D + timedelta(days=1))
    assert after["units"][0]["rto_sellable"] == 2
    assert after["reconciliation"]["mismatches"] == 0


def test_courier_times_are_read_from_the_couriers_own_text():
    stored_as_utc = datetime(2026, 3, 1, 23, 30, tzinfo=UTC)  # server running in UTC
    stored_converted = datetime(2026, 3, 1, 18, 0, tzinfo=UTC)  # server running in IST
    raw = {"current_timestamp": "2026-03-01 23:30:00"}
    for stored in (stored_as_utc, stored_converted):
        assert courier_event_ist("shiprocket_webhook", stored, raw) == (
            datetime(2026, 3, 1, 23, 30), True)
    # No courier time: the stored arrival instant, converted to IST.
    assert courier_event_ist("shiprocket_webhook", stored_as_utc, {}) == (
        datetime(2026, 3, 2, 5, 0), False)
    assert courier_event_ist(
        "nimbuspost_webhook", stored_as_utc, {"event_time": "2026-03-01 23:30:00"}
    ) == (datetime(2026, 3, 2, 5, 0), True)


def test_default_range_is_the_current_ist_month_and_bad_ranges_are_refused():
    today = ist_today()
    assert resolve_range(None, None) == (today.replace(day=1), today)
    assert resolve_range(date(2019, 1, 1), date(2024, 12, 31)) == (
        date(2019, 1, 1), date(2024, 12, 31))
    assert resolve_range(None, date(2025, 2, 17)) == (date(2025, 2, 1), date(2025, 2, 17))
    with pytest.raises(ValidationError):
        resolve_range(date(2025, 2, 2), date(2025, 2, 1))
    with pytest.raises(ValidationError):
        resolve_range(date(2025, 1, 1), date(9999, 12, 31))


# ------------------------------------------------------------------ warehouse
async def test_only_warehouse_402_counts_and_transfers_are_ignored(world: World):
    shipment_id, awb = await world.parcel(quantity=2)
    await dispatch(world, awb)
    await event(world, awb, "DELIVERED", at(D))
    user = await world.user()
    await IMSService(world.db, user).transfer(
        {
            "idempotency_key": uuid.uuid4().hex,
            "source_warehouse_id": world.w402,
            "destination_warehouse_id": world.w251,
            "lines": [{"item_id": world.items["SKU-A"], "quantity": 40}],
        }
    )
    # A (never produced by the automation) deduction recorded against 251.
    other_id, other_awb = await world.parcel(quantity=9, confirm=False)
    other = await world.db.get(Shipment, other_id)
    world.db.add(
        ImsShipmentMovement(
            idempotency_key="foreign", movement_kind="deduction", shipment_id=other_id,
            order_id=other.order_id, awb=other_awb, warehouse_id=world.w251,
            product_key="shopify:p-SKU-A", ims_item_id=world.items["SKU-A"], quantity=9,
            count_unit="Bottle",
            sku_breakdown=[{"sku": "SKU-A", "units": 9, "sold_quantity": 9}],
        )
    )
    await world.db.commit()
    await event(world, other_awb, "DELIVERED", at(D))

    data = await report(world)

    [row] = data["rows"]
    assert figures(row) == (2, 0, 0, 0, 2)
    assert {r["warehouse_code"] for r in data["rows"]} == {"402"}
    assert [(i["code"], i["shipments"]) for i in data["incomplete"]] == [("other_warehouse", 1)]
    [rec] = data["reconciliation"]["rows"]
    assert (rec["delivered"], rec["ledger_deducted_in_range"], rec["matched"]) == (2, 2, True)
    assert data["reconciliation"]["other_warehouse_ledger_rows"] == 0
    assert await world.balance("SKU-A") == 458


async def test_reconciliation_reports_a_ledger_difference(world: World):
    _, awb = await world.parcel(quantity=2)
    await dispatch(world, awb)
    await event(world, awb, "DELIVERED", at(D))
    await world.db.execute(
        update(ImsLedger)
        .where(ImsLedger.movement_type == "shipment_out")
        .values(quantity_delta=-1, quantity_after=ImsLedger.quantity_before - 1)
    )
    await world.db.commit()

    rec = (await report(world))["reconciliation"]

    assert rec["mismatches"] == 1
    assert (rec["rows"][0]["delivered_difference"], rec["rows"][0]["matched"]) == (1, False)


# ---------------------------------------------------------------- Excel + API
async def _mixed(w: World) -> None:
    _, kept = await multi_parcel(w, SKU_A=7, SKU_B=2)
    await dispatch(w, kept)
    await event(w, kept, "DELIVERED", at(D))
    shipment_id, returned = await w.parcel(quantity=6)
    await dispatch(w, returned)
    await event(w, returned, "RTO DELIVERED", at(D))
    await receive(w, shipment_id, SKU_A=(3, 2))
    _, waiting = await w.parcel("SKU-B", 1)
    await dispatch(w, waiting)
    await event(w, waiting, "RTO DELIVERED", at(D))
    _, incomplete = await w.parcel(quantity=1, confirm=False, linked_by_hand=True)
    await dispatch(w, incomplete)
    await event(w, incomplete, "DELIVERED", at(D))


def _rows_of(ws, first_header: str) -> list[dict]:
    """The table under the header row that starts with `first_header`."""
    values = list(ws.iter_rows(values_only=True))
    start = next(i for i, r in enumerate(values) if r[0] == first_header)
    headers = values[start]
    out = []
    for row in values[start + 1 :]:
        if row[0] is None:
            break
        out.append(dict(zip(headers, row, strict=True)))
    return out


COLUMNS = {
    "delivered": "Delivered (units)",
    "delivered_no_deduction": "Of which no 402 deduction recorded (units)",
    "rto_sellable": "RTO sellable (units)",
    "rto_damaged": "RTO damaged / unsellable (units)",
    "rto_missing": "RTO missing (units)",
    "rto_received": "RTO physically received (units)",
    "net_delivered": "Net delivered (units)",
    "awaiting_receipt": "Courier RTO Delivered, awaiting receipt (units, not counted)",
}


async def _reader(db, factory):
    return await factory(db, permission_codes=["ims.read"], email="reader@x.com")


async def test_excel_totals_match_api_totals(
    db_session, make_authenticated_client, world: World
):
    await _mixed(world)
    client = await _reader(db_session, make_authenticated_client)
    params = {"date_from": D.isoformat(), "date_to": ist_today().isoformat()}

    api = (await client.get(URL, params=params)).json()["data"]
    response = await client.get(f"{URL}/export", params=params)

    assert response.status_code == 200
    assert response.headers["content-disposition"].endswith(
        f'{params["date_from"]}_to_{params["date_to"]}.xlsx"')
    book = load_workbook(BytesIO(response.content))
    assert book.sheetnames == [
        "Monthly Summary", "Product Summary", "SKU Breakdown", "Daily Summary",
        "Warehouse 402 Reconciliation", "Shiprocket SKU Packs", "Exceptions"]
    for ws in book:
        assert f"{D:%d-%m-%Y} to {ist_today():%d-%m-%Y}" in ws["A2"].value
        assert ws["A3"].value.startswith("Generated: ") and ws["A3"].value.endswith("IST")
        assert "402" in ws["A4"].value

    [unit] = api["units"]
    assert (unit["delivered"], unit["rto_sellable"], unit["rto_damaged"]) == (13, 3, 2)
    assert (unit["rto_missing"], unit["net_delivered"], unit["awaiting_receipt"]) == (1, 8, 3)

    summary = _rows_of(book["Product Summary"], "Product name")
    sku = _rows_of(book["SKU Breakdown"], "Product name")
    daily = _rows_of(book["Daily Summary"], "Date (IST)")
    monthly = _rows_of(book["Monthly Summary"], "Month")
    for field, label in COLUMNS.items():
        for rows, key, total in (
            (summary, "Product name", "Total"),
            (sku, "Product name", "Total"),
            (daily, "Date (IST)", "Range total"),
            (monthly, "Month", "Range total"),
        ):
            detail = [r[label] for r in rows if r[key] != total]
            [footer] = [r[label] for r in rows if r[key] == total]
            assert sum(detail) == footer == unit[field], (field, key)
    assert {r["SKU"] for r in sku if r["Product name"] != "Total"} == {
        r["sku"] for r in api["rows"]}
    # Each product on the summary sheet is the sum of its SKU rows.
    for product in (r for r in summary if r["Product name"] != "Total"):
        mine = [r for r in sku
                if (r["Product name"], r["Unit"]) == (product["Product name"], product["Unit"])]
        assert sorted(r["SKU"] for r in mine) == product["SKUs"].split(", ")
        for label in COLUMNS.values():
            assert sum(r[label] for r in mine) == product[label], (product["Product name"], label)
    assert len(summary) - 1 == len(api["products"])
    rec = _rows_of(book["Warehouse 402 Reconciliation"], "Product name")
    assert sum(r["Delivered with deduction (units)"] for r in rec) == unit["delivered"]
    assert sum(r["RTO sellable in report (units)"] for r in rec) == unit["rto_sellable"]
    assert {r["Result"] for r in rec} == {"Matched"}


async def test_excel_keeps_pack_quantities_and_marks_kits(
    db_session, make_authenticated_client, world: World
):
    await _kit(world)
    await _pack_sizes(world)
    _, awb = await multi_parcel(world, PACK_30=2, PACK_60=3, KIT=4)
    await dispatch(world, awb)
    await event(world, awb, "DELIVERED", at(D))
    client = await _reader(db_session, make_authenticated_client)

    response = await client.get(
        f"{URL}/export", params={"date_from": D.isoformat(), "date_to": D.isoformat()})

    book = load_workbook(BytesIO(response.content))
    summary = [r for r in _rows_of(book["Product Summary"], "Product name")
               if r["Product name"] != "Total"]
    assert sorted(r["Delivered packs by SKU"] for r in summary) == [
        "KIT: 4 (kit)", "KIT: 4 (kit)", "PACK-30: 2; PACK-60: 3"]
    assert sum(r["Delivered (units)"] for r in summary) == 4 + 8 + 8
    sku = _rows_of(book["SKU Breakdown"], "Product name")
    kit_rows = [r for r in sku if r["SKU"] == "KIT"]
    assert [(r["Delivered packs"], r["Kit component"]) for r in kit_rows] == [(4, "Yes")] * 2
    assert sorted(r["Units per pack"] for r in kit_rows) == [1, 2]
    [total] = [r for r in sku if r["Product name"] == "Total"]
    assert total["Delivered packs"] is None  # packs are never added up


async def test_audit_sheet_is_optional_and_reconciles(
    db_session, make_authenticated_client, world: World
):
    await _mixed(world)
    client = await _reader(db_session, make_authenticated_client)
    params = {
        "date_from": D.isoformat(), "date_to": ist_today().isoformat(), "include_audit": "true"}

    response = await client.get(f"{URL}/export", params=params)

    book = load_workbook(BytesIO(response.content))
    assert book.sheetnames[-1] == "Audit (Order & AWB)"
    main_sheets = book.sheetnames[:5]
    audit = _rows_of(book["Audit (Order & AWB)"], "Date (IST)")
    assert sum(r["Delivered (units)"] or 0 for r in audit) == 13
    assert sum(r["RTO sellable (units)"] or 0 for r in audit) == 3
    assert all(r["Order ID"] and r["AWB"] for r in audit)
    assert any(r["Note"] and r["Note"].startswith("Incomplete") for r in audit)
    # The main sheets carry no order or AWB columns.
    for name in main_sheets:
        text = " ".join(str(c) for row in book[name].iter_rows(values_only=True) for c in row)
        assert not any(r["AWB"] in text for r in audit)


def test_excel_never_turns_text_into_a_formula():
    data = _empty_report()
    common = {"product": "=1+1", "unit": "Bottle", "warehouse_code": "402",
              "kit_component": False, **dict.fromkeys(COLUMNS, 0)}
    data["rows"] = [
        {**common, "sku": "=HYPERLINK(1)", "sku_attributed": True, "units_per_pack": [1],
         "delivered_packs": 0, "awaiting_packs": 0}
    ]
    data["products"] = [
        {**common, "skus": ["=HYPERLINK(1)"], "packs": [], "unsplit_returns": False}
    ]
    book = load_workbook(BytesIO(to_xlsx(data)))
    for name in ("Product Summary", "SKU Breakdown"):
        cells = [c for row in book[name].iter_rows() for c in row
                 if c.value in ("=1+1", "=HYPERLINK(1)")]
        assert len(cells) == 2 and {c.data_type for c in cells} == {"s"}


def _empty_report() -> dict:
    return {
        "filters": {"date_from": "2026-01-01", "date_to": "2026-01-31"},
        "generated_at": "2026-02-01T10:00:00+05:30",
        "warehouse": {"code": "402"},
        "units": [], "products": [], "rows": [], "daily": [], "monthly": [], "incomplete": [],
        "exceptions": [],
        "courier": {
            "coverage": {"spans": [], "covers_range": False, "needed_from": "2025-11-02"},
            "parcels": dict.fromkeys(
                ("delivered", "rto_delivered", "rto_in_progress", "cancelled"), 0),
            "matched": dict.fromkeys(("delivered", "rto_delivered", "unmatched_awbs"), 0),
            "tracking": {"pending": 0}, "skus": [], "daily": [], "skus_without_conversion": 0,
        },
        "shipments": dict.fromkeys(
            ("delivered_counted", "delivered_with_deduction", "delivered_without_deduction",
             "delivered_incomplete", "rto_received", "awaiting_receipt",
             "courier_rto_incomplete"), 0),
        "warnings": dict.fromkeys(
            ("delivered_undated", "rto_delivered_undated", "delivered_dated_by_arrival",
             "delivered_and_returned", "unattributed_returns"), 0),
        "reconciliation": {"rows": [], "mismatches": 0, "other_warehouse_ledger_rows": 0},
    }


async def test_api_needs_ims_read_and_validates_dates(
    db_session, client, make_authenticated_client, world: World
):
    assert (await client.get(URL)).status_code == 401
    assert (await client.get(f"{URL}/export")).status_code == 401
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="outsider@x.com")
    assert (await outsider.get(URL)).status_code == 403
    assert (await outsider.get(f"{URL}/export")).status_code == 403
    reader = await _reader(db_session, make_authenticated_client)
    bad = await reader.get(URL, params={"date_from": "2026-02-02", "date_to": "2026-02-01"})
    assert bad.status_code in (400, 422)
    default = (await reader.get(URL)).json()["data"]
    assert default["filters"] == {
        "date_from": ist_today().replace(day=1).isoformat(),
        "date_to": ist_today().isoformat(),
    }
    assert "audit" not in default
