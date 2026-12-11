"""Delivered Products and RTO Products by IMS category.

Courier and Shopify data come through the real fetch code with fake responses;
OMS orders, conversions, deliveries and staff receipts through the real
services. No network.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, timedelta
from io import BytesIO

import pytest
from app.core.exceptions import ConflictError, IntegrationError
from app.core.timezone import ist_today
from app.integrations.shopify.report_fetch import fetch_orders, fetch_products, read_only
from app.models.commerce_snapshot import CommerceOrderSnapshot, CommerceVariantSnapshot
from app.models.ims import ImsLedger
from app.models.ims_shipment_stock import ImsSkuUnitRule
from app.models.order import Order
from app.models.shipment import Shipment
from app.services import ims_catalog
from app.services.ims_delivered_products import (
    LABEL_UNITS,
    DeliveredProducts,
    rto_xlsx,
    to_xlsx,
)
from app.services.ims_shipment_stock_service import ShipmentStockService
from openpyxl import load_workbook
from sqlalchemy import func, select

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import START, World, activate, hold_automatic_rto
from tests.test_ims_delivery_report import at, dispatch, event
from tests.test_ims_delivery_report_courier import courier_order, load, stamp, stock_state

D = (START + timedelta(days=3)).date()
URL = "/api/v1/ims/delivery-report"
PAAN, PAAN_X2 = "AW-HM-PN-60", "AW-HM-PN-120"
ARJUNA, GUMMY = "ARJ-PLS-30", "AW-SG-GM-30"
BIG = "AW-HM-PN-100g"  # not on the Categories page and never approved


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)


@pytest.fixture
async def world(db_session) -> World:
    w = await World(db_session).setup()
    # Real IMS category SKUs, with conversions approved for these three only.
    await w.item(PAAN, product="p-hm", stock=500)
    await w.item(PAAN_X2, product="p-hm")
    await w.item(ARJUNA, product="p-arj", stock=500)
    await w.item(BIG, product="big")
    await w.approve(PAAN, (PAAN, 1), unit="Outer")
    await w.approve(PAAN_X2, (PAAN, 2), unit="Outer")
    await w.approve(ARJUNA, (ARJUNA, 1), unit="Bottle")
    return w


# ------------------------------------------------------------------ fake Shopify
def shop_order(number: str, items: list[tuple], parcels: list[tuple]) -> dict:
    """items: (line, sku, quantity[, variant, product]); parcels: (awbs, {line: n}[, status])."""
    def item(line, sku, quantity, variant=None, product=None):
        return {"node": {
            "id": f"gid://shopify/LineItem/{line}", "sku": sku, "quantity": quantity,
            "title": f"Title {sku}", "variantTitle": None,
            "variant": {
                "id": f"gid://shopify/ProductVariant/{variant or line}", "sku": sku,
                "product": {"id": f"gid://shopify/Product/{product or line}"}},
        }}

    def parcel(awbs, lines, status="SUCCESS"):
        return {
            "status": status, "displayStatus": "DELIVERED",
            "trackingInfo": [{"number": a} for a in awbs],
            "fulfillmentLineItems": {"pageInfo": {"hasNextPage": False}, "edges": [
                {"node": {"quantity": n, "lineItem": {"id": f"gid://shopify/LineItem/{line}"}}}
                for line, n in lines.items()]},
        }

    return {
        "id": f"gid://shopify/Order/{abs(hash(number)) % 10**9}", "name": f"#{number}",
        "createdAt": f"{(D - timedelta(days=5)).isoformat()}T10:00:00Z", "cancelledAt": None,
        "lineItems": {"pageInfo": {"hasNextPage": False}, "edges": [item(*i) for i in items]},
        "fulfillments": [parcel(*p) for p in parcels],
    }


def shopify(nodes: list[dict], asked: list[str] | None = None):
    async def execute(query: str, variables: dict) -> dict:
        names = re.findall(r"name:([A-Za-z0-9_-]+)", variables["query"])
        if asked is not None:
            asked.extend(names)
        return {"orders": {"edges": [{"node": n} for n in nodes
                                     if n["name"].lstrip("#") in names]}}

    return execute


async def shop(*nodes: dict):
    return await fetch_orders(_TestSessionLocal, shopify(list(nodes)), pause_seconds=0)


async def report(w: World, start: date = D, end: date | None = None, **kw) -> dict:
    w.db.expire_all()
    return await DeliveredProducts(w.db).build(date_from=start, date_to=end or ist_today(), **kw)


def product(data: dict, name: str, section: str = "delivered") -> dict:
    [found] = [p for c in data[section]["categories"] for p in c["products"] if p["name"] == name]
    return found


def units(row: dict) -> dict[str, int]:
    return {u["unit"]: u["quantity"] for u in row["units"]}


def packs(row: dict, key: str = "packs") -> dict[str, int]:
    return {p["sku"]: p["quantity"] for p in row[key]}


def rto_row(data: dict, name: str, unit: str) -> tuple[int, int, int, int]:
    [u] = [u for u in product(data, name, "rto")["units"] if u["unit"] == unit]
    return u["sellable"], u["damaged"], u["missing"], u["awaiting"]


async def oms_order(w: World, *lines: tuple[str, int], awbs: int = 0):
    order_id, _ = await w.order(*lines)
    number = (await w.db.get(Order, order_id)).order_number.lstrip("#")
    made = [f"AWB{uuid.uuid4().hex[:10].upper()}" for _ in range(max(awbs, 1))]
    if awbs:
        for awb in made:
            await w.shipment(order_id, awb)
    return number, made


# -------------------------------------------------------------- product master
async def test_every_category_and_product_is_listed_even_with_zero(world: World):
    data = await report(world)

    for section in ("delivered", "rto"):
        names = {c["category"]: [p["name"] for p in c["products"]]
                 for c in data[section]["categories"]}
        assert list(names)[:3] == [
            "Herbal Masala", "Ayurvedic Products", "Nutraceutical Products"]
        assert names["Herbal Masala"][:3] == [
            "Paan Flavour", "Gutka Flavour", "Royal Tobacco Flavour"]
        assert {"Sleep Gummies (30)", "Beauty Gummies"} <= set(names["Nutraceutical Products"])
    assert data["delivered"]["units"] == [] and data["rto"]["units"] == []
    assert product(data, "Gutka Flavour")["units"] == []
    assert product(data, "Paan Flavour")["approved_unit"] == "Outer"


# ---------------------------------------------------------- Shopify contents
async def test_each_awb_counts_the_items_of_its_own_shopify_fulfilment(world: World):
    order = shop_order(
        "AWL1", [(1, PAAN, 4), (2, PAAN_X2, 3), (3, ARJUNA, 5), (4, BIG, 6)],
        [(["A1"], {1: 4, 4: 6}), (["A2"], {2: 3, 3: 5})])
    both = [(PAAN, 4), (PAAN_X2, 3), (ARJUNA, 5), (BIG, 6)]
    await load(
        courier_order("AWL1", "A1", both, delivered=stamp(D)),
        courier_order("AWL1", "A2", both, delivered=stamp(D + timedelta(days=1))),
    )
    await shop(order)
    before = await stock_state(world)

    first = await report(world, D, D)
    assert units(product(first, "Paan Flavour")) == {"Outer": 4}
    assert packs(product(first, "Product big")) == {BIG: 6}  # no conversion

    data = await report(world)
    d = data["delivered"]
    assert units(product(data, "Paan Flavour")) == {"Outer": 10}  # 4 + 3 x 2
    assert units(product(data, "Arjuna Plus Tablets")) == {"Bottle": 5}
    # Units stay separate and unconverted SKUs are never added to them.
    assert d["units"] == [{"unit": "Bottle", "quantity": 5}, {"unit": "Outer", "quantity": 10}]
    assert d["packs_awaiting_unit"] == 6 and d["skus_missing_conversion"] == 1
    s = d["shipments"]
    assert (s["delivered"], s["matched_to_order"], s["awb_confirmed_in_shopify"],
            s["verified"], s["awaiting_unit_approval"], s["exceptions"]) == (2, 2, 2, 2, 1, 0)
    assert {o["awb"]: o["items"] for o in d["orders"]} == {
        "A1": f"{PAAN} × 4; {BIG} × 6", "A2": f"{PAAN_X2} × 3; {ARJUNA} × 5"}
    assert await stock_state(world) == before


async def test_unreliable_matches_are_exceptions_not_guesses(world: World):
    await load(
        courier_order("AWL1", "A1", [(ARJUNA, 1)], delivered=stamp(D)),  # AWB unknown to Shopify
        courier_order("AWL2", "A2", [(ARJUNA, 2)], delivered=stamp(D)),  # lines differ
        courier_order("AWL3", "A3", [(ARJUNA, 1)], delivered=stamp(D)),  # shared fulfilment
        courier_order("AWL4", "A4", [(ARJUNA, 9)], delivered=stamp(D)),  # no order anywhere
    )
    await shop(
        shop_order("AWL1", [(1, ARJUNA, 1)], [(["OTHER"], {1: 1})]),
        shop_order("AWL2", [(2, ARJUNA, 3)], [(["A2"], {2: 3})]),
        shop_order("AWL3", [(3, ARJUNA, 2)], [(["A3", "A3B"], {3: 2})]),
    )

    data = await report(world)

    d = data["delivered"]
    assert d["units"] == [] and d["shipments"]["exceptions"] == 4
    assert {r["code"]: r["parcels"] for r in d["exception_reasons"]} == {
        "awb_not_in_shopify": 1, "contents_mismatch": 1, "shared_fulfilment": 1,
        "unmatched_order": 1}
    assert d["shipments"]["matched_to_order"] == 3
    assert product(data, "Arjuna Plus Tablets")["has_unverified"] is True
    assert [o["verified"] for o in d["orders"]] == [False] * 4


def test_every_categories_sku_has_a_verified_conversion():
    labelled = {
        sku for groups in ims_catalog.CURATED_CATALOG.values() for g in groups
        for sku, _ in g["skus"]
    }
    assert set(LABEL_UNITS) == labelled | set(ims_catalog.RETIRED_SKUS)
    assert LABEL_UNITS["AW-HM-CR-180"] == ("Outer", 3)
    assert LABEL_UNITS["ARJ-PLS-60"] == ("Bottle", 2)
    assert LABEL_UNITS["AW-BV-GM-60"] == ("Jar", 2)  # the "2 free" offer is not counted


async def test_categories_labels_convert_without_storing_rules_and_approval_wins(
    world: World,
):
    gutka, beauty = "AW-HM-CR-180", "AW-BV-GM-60"
    await load(
        courier_order("AWL1", "A1", [(gutka, 2), (beauty, 3)], delivered=stamp(D)),
        courier_order("AWL2", "A2", [(gutka, 5)], "RTO DELIVERED", rto_delivered=stamp(D),
                      rto_initiated=stamp(D)),
    )
    await shop(
        shop_order("AWL1", [(1, gutka, 2), (2, beauty, 3)], [(["A1"], {1: 2, 2: 3})]),
        shop_order("AWL2", [(3, gutka, 5)], [(["A2"], {3: 5})]),
    )
    rules = select(func.count()).select_from(ImsSkuUnitRule)
    before = (await world.db.scalar(rules), await stock_state(world))

    data = await report(world, D, D)

    assert data["delivered"]["units"] == [
        {"unit": "Jar", "quantity": 6}, {"unit": "Outer", "quantity": 6}]
    assert data["delivered"]["packs_awaiting_unit"] == 0
    [made] = product(data, "Gutka Flavour")["converted"]
    assert (made["sku"], made["quantity"], made["per_pack"], made["units"], made["basis"]) == (
        gutka, 2, 3, 6, "Verified SKU table")
    # Awaiting receipt is converted too, and is still not received stock.
    assert rto_row(data, "Gutka Flavour", "Outer") == (0, 0, 0, 15)
    assert data["rto"]["units"][0]["received"] == 0
    assert (await world.db.scalar(rules), await stock_state(world)) == before

    # A conversion approved in Shipment Stock overrides the label.
    await world.item(gutka, product="p-hm")
    await world.approve(gutka, (gutka, 4), unit="Outer")
    data = await report(world, D, D)
    assert [u["quantity"] for u in data["delivered"]["units"] if u["unit"] == "Outer"] == [8]


async def test_variant_ids_map_through_shopify_and_unknown_skus_are_listed(
    world: World, db_session
):
    async def execute(query: str, variables: dict) -> dict:
        return {"products": {"pageInfo": {"hasNextPage": False}, "edges": [
            {"node": {"id": "gid://shopify/Product/900", "title": "Aayush Herbal Combo Pouch",
                      "productType": "Herbal Masala", "status": "ACTIVE", "variants": {
                          "pageInfo": {"hasNextPage": False}, "edges": [
                              {"node": {"id": "gid://shopify/ProductVariant/7001", "sku": "",
                                        "title": "30 pouch"}}]}}},
            {"node": {"id": "gid://shopify/Product/901", "title": "Pouch Mix",
                      "productType": "Herbal Masala", "status": "ACTIVE", "variants": {
                          "pageInfo": {"hasNextPage": False}, "edges": [
                              {"node": {"id": "gid://shopify/ProductVariant/7002", "sku": "",
                                        "title": "60 pouch"}}]}}},
        ]}}

    fetched = await fetch_products(_TestSessionLocal, execute, pause_seconds=0)
    assert (fetched.products, fetched.variants, fetched.complete) == (2, 2, True)
    await load(courier_order("AWL1", "A1", [("7002", 2), ("MYSTERY", 1)], delivered=stamp(D)))
    await shop(shop_order(
        "AWL1", [(1, "", 2, 7002, 901), (2, "MYSTERY", 1)], [(["A1"], {1: 2, 2: 1})]))

    data = await report(world)

    # "Pouch Mix" is a product; the combo is excluded as every kit is.
    assert packs(product(data, "Pouch Mix")) == {"7002": 2}
    names = [p["name"] for c in data["delivered"]["categories"] for p in c["products"]]
    assert "Aayush Herbal Combo Pouch" not in names
    assert [(u["sku"], u["quantity"]) for u in data["unknown_skus"]] == [("MYSTERY", 1)]
    s = data["delivered"]["shipments"]
    assert (s["verified"], s["matched_to_products"], s["with_unknown_sku"]) == (1, 0, 1)


async def test_a_deleted_variant_is_listed_as_unmapped_not_as_a_mismatch(world: World):
    await load(
        courier_order("AWL1", "A1", [("5091", 2), (ARJUNA, 1)], delivered=stamp(D)),
        courier_order("AWL2", "A2", [("5092", 2)], delivered=stamp(D)),
    )
    orders = [
        shop_order("AWL1", [(1, "", 2), (2, ARJUNA, 1)], [(["A1"], {1: 2, 2: 1})]),
        shop_order("AWL2", [(3, "", 3)], [(["A2"], {3: 3})]),  # quantities differ
    ]
    for order, line in zip(orders, (0, 0), strict=True):
        node = order["lineItems"]["edges"][line]["node"]
        node.update(variant=None, title="Custom pouch")
    await shop(*orders)

    data = await report(world)

    d = data["delivered"]
    assert d["units"] == [{"unit": "Bottle", "quantity": 1}]
    assert [(u["sku"], u["quantity"]) for u in data["unknown_skus"]] == [
        ("Deleted variant: Custom pouch", 2)]
    assert [(r["code"], r["parcels"]) for r in d["exception_reasons"]] == [
        ("contents_mismatch", 1)]


async def test_shopify_fetch_is_read_only_resumable_and_keeps_no_customer_data(world: World):
    with pytest.raises(IntegrationError):
        await read_only(shopify([]))("mutation { orderUpdate { id } }", {"query": ""})
    await load(
        courier_order("AWL1", "A1", [(ARJUNA, 1)], delivered=stamp(D)),
        courier_order("AWL2", "A2", [(ARJUNA, 1)], delivered=stamp(D)),
        courier_order("AWL3", "A3", [(ARJUNA, 1)], "IN TRANSIT"),  # neither delivered nor RTO
    )
    cut = shop_order("AWL2", [(2, ARJUNA, 1)], [(["A2"], {2: 1})])
    cut["lineItems"]["pageInfo"]["hasNextPage"] = True
    asked: list[str] = []

    first = await fetch_orders(
        _TestSessionLocal,
        shopify([shop_order("AWL1", [(1, ARJUNA, 1)], [(["A1"], {1: 1})]), cut], asked),
        pause_seconds=0)

    assert sorted(asked) == ["AWL1", "AWL2"]
    assert (first.found, first.truncated, first.not_found) == (1, 1, 1)
    asked.clear()
    await fetch_orders(_TestSessionLocal, shopify([], asked), pause_seconds=0)
    assert asked == ["AWL2"]  # the stored order is not asked again
    columns = {c.name for m in (CommerceOrderSnapshot, CommerceVariantSnapshot)
               for c in m.__table__.columns}
    assert not columns & {"email", "customer_name", "phone", "shipping_address", "price"}


# ---------------------------------------------------------------- delivered only
async def test_only_delivered_parcels_appear_as_delivered(world: World):
    for status in ("OUT FOR DELIVERY", "IN TRANSIT", "UNDELIVERED"):
        _, [awb] = await oms_order(world, (ARJUNA, 1), awbs=1)
        await dispatch(world, awb)
        await event(world, awb, status, at(D))
    orders = []
    for status in ("OUT FOR DELIVERY", "IN TRANSIT", "CANCELED", "RTO DELIVERED", "LOST",
                   "UNDELIVERED-1ST ATTEMPT"):
        number, [awb] = await oms_order(world, (ARJUNA, 1))
        orders.append(courier_order(
            number, awb, [(ARJUNA, 1)], status,
            delivered=stamp(D) if status in ("RTO DELIVERED", "LOST") else ""))
    good, [awb] = await oms_order(world, (ARJUNA, 2))
    orders.append(courier_order(good, awb, [(ARJUNA, 2)], delivered=stamp(D)))
    await load(*orders)

    data = await report(world)

    assert data["delivered"]["units"] == [{"unit": "Bottle", "quantity": 2}]
    assert [o["awb"] for o in data["delivered"]["orders"]] == [awb]


async def test_orders_delivered_outside_the_courier_are_reported_not_counted(world: World):
    unshipped = [
        courier_order(number, f"NONE-{number}", [(ARJUNA, n)], "SELF FULFILLED")
        for number, n in (("AWL2", 5), ("AWL3", 7))
    ]
    for record in unshipped:
        record["shipments"][0]["awb"] = ""  # the courier never assigned one
    await load(courier_order("AWL1", "A1", [(ARJUNA, 1)], delivered=stamp(D)), *unshipped)
    elsewhere = shop_order("AWL2", [(2, ARJUNA, 5)], [(["OTHER2"], {2: 5})])
    # 18:30 UTC is the next day in India.
    before_midnight = f"{(D - timedelta(days=1)).isoformat()}T18:30:00Z"
    elsewhere["fulfillments"][0]["deliveredAt"] = before_midnight
    pending = shop_order("AWL3", [(3, ARJUNA, 7)], [(["OTHER3"], {3: 7})])
    pending["fulfillments"][0]["displayStatus"] = "IN_TRANSIT"
    result = await shop(
        shop_order("AWL1", [(1, ARJUNA, 1)], [(["A1"], {1: 1})]), elsewhere, pending)
    assert result.wanted == 3

    data = await report(world, D, D, full=True)

    assert data["delivered"]["units"] == [{"unit": "Bottle", "quantity": 1}]
    assert data["delivered"]["outside_courier"] == {
        "delivered_per_shopify": 1, "not_checked": 0}
    previous = await report(world, D - timedelta(days=1), D - timedelta(days=1))
    assert previous["delivered"]["outside_courier"]["delivered_per_shopify"] == 0
    book = load_workbook(BytesIO(to_xlsx(data)))
    text = [str(c) for r in book["Data Exceptions"].iter_rows(values_only=True) for c in r]
    assert any("outside Shiprocket" in c for c in text)


async def test_same_awb_and_repeated_scans_count_once(world: World):
    number, [awb] = await oms_order(world, (PAAN, 2), awbs=1)
    for when in (at(D), at(D), at(D, "13:00:00"), at(D + timedelta(days=1))):
        await event(world, awb, "DELIVERED", when)
    twin = courier_order(number, awb, [(PAAN, 2)], delivered=stamp(D))
    again = {**twin, "id": 555, "shipments": [{**twin["shipments"][0], "id": "S-OTHER"}]}
    await load(twin, again, tracking={awb: [("DELIVERED", stamp(D)), ("DELIVERED", stamp(D))]})

    data = await report(world)

    assert data["delivered"]["units"] == [{"unit": "Outer", "quantity": 2}]
    assert data["delivered"]["shipments"]["delivered"] == 1
    assert (await report(world, D + timedelta(days=1)))["delivered"]["units"] == []


async def test_oms_orders_with_several_awbs_count_once(world: World):
    number, (first, second) = await oms_order(world, (ARJUNA, 5), awbs=2)
    await event(world, first, "DELIVERED", at(D))
    partial = await report(world)
    assert [r["code"] for r in partial["delivered"]["exception_reasons"]] == ["split_order"]

    await event(world, second, "DELIVERED", at(D + timedelta(days=1)))
    data = await report(world)
    assert data["delivered"]["units"] == [{"unit": "Bottle", "quantity": 5}]
    assert (await report(world, D, D))["delivered"]["units"] == []


async def test_an_oms_only_parcel_is_confirmed_by_its_own_awb(world: World):
    """No courier snapshot (webhook or NimbusPost): the OMS AWB finds the fulfilment."""
    number, (listed, oms_only) = await oms_order(world, (ARJUNA, 5), awbs=2)
    await load(courier_order(number, listed, [(ARJUNA, 5)], delivered=stamp(D)))
    await event(world, oms_only, "DELIVERED", at(D))
    await shop(shop_order(
        number, [(1, ARJUNA, 5)], [([listed], {1: 2}), ([oms_only], {1: 3})]))

    data = await report(world, full=True)

    d = data["delivered"]
    assert d["units"] == [{"unit": "Bottle", "quantity": 5}]
    assert (d["shipments"]["awb_confirmed_in_shopify"], d["shipments"]["exceptions"]) == (2, 0)
    assert {o["awb"]: o["items"] for o in d["orders"]} == {
        listed: f"{ARJUNA} × 2", oms_only: f"{ARJUNA} × 3"}


async def test_today_and_custom_ranges_follow_ist(world: World):
    today = ist_today()
    yesterday = today - timedelta(days=1)
    orders = []
    for day, clock, quantity in (
        (today, "00:00:00", 1), (yesterday, "23:59:59", 2), (D, "12:00:00", 4)
    ):
        number, [awb] = await oms_order(world, (ARJUNA, quantity))
        orders.append(courier_order(
            number, awb, [(ARJUNA, quantity)], delivered=stamp(day, clock), created=D))
    await load(*orders)

    async def bottles(start: date, end: date) -> int:
        found = (await report(world, start, end))["delivered"]["units"]
        return sum(u["quantity"] for u in found)

    assert await bottles(today, today) == 1
    assert await bottles(yesterday, yesterday) == 2
    assert await bottles(D, D) == 4
    assert await bottles(D, today) == 7
    default = await DeliveredProducts(world.db).build()
    assert default["filters"] == {
        "date_from": today.replace(day=1).isoformat(), "date_to": today.isoformat()}


# ------------------------------------------------------------------------- RTO
async def test_rto_states_are_parcel_counts_and_awaiting_is_not_received(world: World):
    rows = []
    for n, (status, quantity) in enumerate(
        (("RTO INITIATED", 1), ("RTO IN TRANSIT", 2), ("REACHED BACK AT SELLER CITY", 3),
         ("RTO DELIVERED", 4), ("DELIVERED", 8)), start=1):
        rows.append(courier_order(
            f"AWL{n}", f"A{n}", [(ARJUNA, quantity)], status,
            rto_initiated="" if status == "DELIVERED" else stamp(D),
            rto_delivered=stamp(D) if status == "RTO DELIVERED" else "",
            delivered=stamp(D) if status == "DELIVERED" else ""))
    await load(*rows, tracking={"A4": [("RTO DELIVERED", stamp(D)),
                                       ("RTO DELIVERED", stamp(D))]})
    await shop(*(shop_order(f"AWL{n}", [(n, ARJUNA, q)], [([f"A{n}"], {n: q})])
                 for n, q in enumerate((1, 2, 3, 4, 8), start=1)))

    data = await report(world)

    r = data["rto"]
    s = r["shipments"]
    assert (s["initiated"], s["in_transit"], s["delivered"], s["awaiting_receipt"],
            s["received"]) == (1, 2, 1, 1, 0)
    assert r["units"] == [{"unit": "Bottle", "received": 0, "sellable": 0, "damaged": 0,
                           "missing": 0, "awaiting": 4, "unreconciled": 0}]
    assert rto_row(data, "Arjuna Plus Tablets", "Bottle") == (0, 0, 0, 4)
    # Returned parcels only, in the RTO list; delivered only, in the delivered list.
    assert sorted(o["awb"] for o in r["orders"]) == ["A1", "A2", "A3", "A4"]
    assert [o["awb"] for o in data["delivered"]["orders"]] == ["A5"]


async def test_staff_receipts_count_actual_quantities_and_reconcile(world: World):
    # Partial return: 6 sellable, 3 damaged, 1 missing.
    shipment_id, awb = await world.parcel(ARJUNA, 10)
    await dispatch(world, awb)
    await event(world, awb, "RTO DELIVERED", at(D))
    await event(world, awb, "RTO DELIVERED", at(D, "15:00:00"))
    waiting_id, waiting = await world.parcel(ARJUNA, 2)
    await dispatch(world, waiting)
    await event(world, waiting, "RTO DELIVERED", at(D))
    [move] = await world.movements(shipment_id)
    service = ShipmentStockService(world.db, await world.user())
    lines = [{"movement_id": move.id, "sellable_quantity": 6, "damaged_quantity": 3}]
    await service.confirm_return(shipment_id, lines)
    with pytest.raises(ConflictError, match="already been confirmed"):
        await ShipmentStockService(world.db, await world.user()).confirm_return(
            shipment_id, lines)
    before = await stock_state(world)

    data = await report(world)

    r = data["rto"]
    assert rto_row(data, "Arjuna Plus Tablets", "Bottle") == (6, 3, 1, 2)
    assert r["units"][0]["received"] == 9
    s = r["shipments"]
    assert (s["received"], s["awaiting_receipt"], r["receipt_lines"]) == (1, 1, 1)
    restored = await world.db.scalar(
        select(func.sum(ImsLedger.quantity_delta)).where(
            ImsLedger.movement_type == "shipment_return_in"))
    assert restored == r["units"][0]["sellable"] == 6
    got = next(o for o in r["orders"] if o["awb"] == awb)
    assert (got["status"], got["sellable"], got["damaged"], got["missing"]) == (
        "Physically received by staff", 6, 3, 1)
    assert await stock_state(world) == before
    # Dated by the receipt: yesterday has the courier event but nothing received.
    old = await report(world, D, D)
    assert old["rto"]["units"] == [] or old["rto"]["units"][0]["received"] == 0
    assert (await report(world, ist_today(), ist_today()))["rto"]["units"][0]["received"] == 9


# --------------------------------------------------------------------- Excel
def table(sheet, first: str) -> list[dict]:
    values = list(sheet.iter_rows(values_only=True))
    start = next(i for i, r in enumerate(values) if r[0] == first)
    out = []
    for row in values[start + 1:]:
        if row[0] is None:
            break
        out.append(dict(zip(values[start], row, strict=True)))
    return out


async def test_excel_exports_list_every_product_and_keep_units_apart(world: World):
    await load(
        courier_order(
            "AWL1", "A1", [(PAAN_X2, 3), (ARJUNA, 2), (GUMMY, 4), (BIG, 7)], delivered=stamp(D)),
        courier_order("AWL2", "A2", [(ARJUNA, 5)], "RTO DELIVERED", rto_delivered=stamp(D),
                      rto_initiated=stamp(D)),
    )
    await shop(
        shop_order("AWL1", [(1, PAAN_X2, 3), (2, ARJUNA, 2), (3, GUMMY, 4), (5, BIG, 7)],
                   [(["A1"], {1: 3, 2: 2, 3: 4, 5: 7})]),
        shop_order("AWL2", [(4, ARJUNA, 5)], [(["A2"], {4: 5})]),
    )
    data = await report(world, D, D, full=True)

    book = load_workbook(BytesIO(to_xlsx(data)))
    assert book.sheetnames == [
        "Delivered Products", "SKU Breakdown", "Delivered Orders", "Data Exceptions"]
    rows = table(book["Delivered Products"], "Category")
    listed = [r for r in rows if r["Product"] != "Overall total"]
    everything = [p["name"] for c in data["delivered"]["categories"] for p in c["products"]]
    assert [r["Product"] for r in listed] == everything
    assert {r["Date range"] for r in rows} == {f"{D:%d-%m-%Y} to {D:%d-%m-%Y}"}
    totals = {r["Approved counting unit"]: r["Delivered quantity (units)"]
              for r in rows if r["Product"] == "Overall total"}
    assert totals == {"Bottle": 2, "Jar": 4, "Outer": 6}
    gummy = next(r for r in listed if r["Product"] == "Sleep Gummies (30)")
    assert gummy["Delivered quantity (units)"] == 4
    assert gummy["SKU breakdown"] == f"{GUMMY}: 4 packs × 1 = 4 Jar"
    big = next(r for r in listed if r["Product"] == "Product big")
    assert (big["Delivered quantity (units)"], big["Approved counting unit"]) == (0, "Not approved")
    assert big["SKU packs without approved unit"] == f"{BIG} (Courier {BIG}): 7"
    sheet = {r["SKU"]: r for r in table(book["SKU Breakdown"], "Category")}
    assert {
        sku: (r["Delivered packs"], r["Units per pack"], r["Delivered units"],
              r["Conversion from"])
        for sku, r in sheet.items()
    } == {
        PAAN_X2: (3, 2, 6, "Approved SKU conversion"),
        ARJUNA: (2, 1, 2, "Approved SKU conversion"),
        GUMMY: (4, 1, 4, "Verified SKU table"),
        BIG: (7, None, None, "No conversion"),
    }
    assert [o["AWB"] for o in table(book["Delivered Orders"], "Delivered date (IST)")] == ["A1"]

    book = load_workbook(BytesIO(rto_xlsx(data)))
    assert book.sheetnames == [
        "RTO Products", "SKU Breakdown", "RTO Orders", "Data Exceptions"]
    rows = table(book["RTO Products"], "Category")
    assert [r["Product"] for r in rows if r["Product"] != "Overall total"] == everything
    arjuna = next(r for r in rows if r["Product"] == "Arjuna Plus Tablets")
    assert (arjuna["Sellable RTO"], arjuna["Damaged RTO"], arjuna["Awaiting receipt (units)"],
            arjuna["Approved counting unit"]) == (0, 0, 5, "Bottle")
    assert [o["AWB"] for o in table(book["RTO Orders"], "RTO status")] == ["A2"]


# ----------------------------------------------------------------------- API
async def test_api_needs_ims_read_and_writes_nothing(
    db_session, client, make_authenticated_client, world: World
):
    paths = [f"{URL}/delivered-products", f"{URL}/delivered-products/export",
             f"{URL}/rto-products/export"]
    for path in paths:
        assert (await client.get(path)).status_code == 401
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="o@x.com")
    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="r@x.com")
    before = await stock_state(world)
    for path in paths:
        assert (await outsider.get(path)).status_code == 403
        assert (await reader.get(path)).status_code == 200
    rto = await reader.get(f"{URL}/rto-products/export")
    assert "rto-products_" in rto.headers["content-disposition"]
    assert await stock_state(world) == before
    assert (await db_session.execute(select(Shipment))).scalars().all() == []


async def test_inactive_sku_leaves_the_order_quantities_and_unknown_ones_show_registration(
    world: World, db_session
):
    from app.models.ims_sku import SOURCE_MANUAL, SOURCE_SYNCED, ImsSku

    both = [(PAAN, 4), (ARJUNA, 5), ("MYSTERY", 2)]
    await load(courier_order("AWL1", "A1", both, delivered=stamp(D)))
    await shop(shop_order(
        "AWL1", [(1, PAAN, 4), (2, ARJUNA, 5), (3, "MYSTERY", 2)], [(["A1"], {1: 4, 2: 5, 3: 2})]))
    before = await stock_state(world)
    first = await report(world, D, D)
    assert units(product(first, "Paan Flavour")) == {"Outer": 4}
    assert first["inactive_skus"] == []
    assert [(u["sku"], u["registered"]) for u in first["unknown_skus"]] == [("MYSTERY", False)]

    db_session.add_all([
        ImsSku(sku=PAAN, sku_key=PAAN.casefold(), name="Paan", source=SOURCE_SYNCED, is_active=False),
        ImsSku(sku="MYSTERY", sku_key="mystery", name="Mystery", source=SOURCE_MANUAL),
    ])
    await db_session.commit()
    after = await report(world, D, D)
    assert product(after, "Paan Flavour")["units"] == []  # deactivated: out of the totals
    assert units(product(after, "Arjuna Plus Tablets")) == {"Bottle": 5}  # others unchanged
    assert after["inactive_skus"] == [{"sku": PAAN, "packs": 4}]  # shown, not lost
    assert [(u["sku"], u["registered"]) for u in after["unknown_skus"]] == [("MYSTERY", True)]
    assert await stock_state(world) == before  # no stock or history touched
