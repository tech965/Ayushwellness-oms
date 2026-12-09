"""Delivered Products from Shopify only: the fetch (with a fake Shopify), the
SKU conversions, what counts as delivered, and the Excel export. No network.
"""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime
from io import BytesIO

import pytest
from app.core.exceptions import ValidationError
from app.integrations.shopify import report_fetch
from app.integrations.shopify.errors import ShopifyApiError
from app.integrations.shopify.report_fetch import fetch_updated_orders
from app.models.commerce_snapshot import CommerceOrderSnapshot
from app.models.courier_snapshot import CourierFetchRun
from app.models.ims import ImsLedger
from app.services import ims_catalog
from app.services.ims_shopify_delivered import (
    BUNDLE,
    CANCELLED_ORDER,
    NO_ITEMS,
    NO_SKU,
    NO_STATUS,
    NO_TIME,
    OVER_ORDERED,
    PRODUCTS,
    SEVERAL_AWBS,
    SHARED_AWB,
    SKU_UNITS,
    UNKNOWN_SKU,
    build,
    to_xlsx,
)
from openpyxl import load_workbook
from sqlalchemy import func, select

from tests.conftest import _TestSessionLocal

DAY = date(2026, 11, 10)
NOON = "2026-11-10T06:30:00Z"  # 12:00 IST on DAY
PN120, BF90, SG60 = "AW-HM-PN-120", "AW-BF-CP-90", "AW-SG-GM-60"


# ------------------------------------------------------------------ fake Shopify
def gid(kind: str, number: object) -> str:
    return f"gid://shopify/{kind}/{number}"


def connection(nodes: list[dict], more: str | None = None) -> dict:
    return {
        "pageInfo": {"hasNextPage": more is not None, "endCursor": more},
        "edges": [{"node": n} for n in nodes],
    }


def line(number: int, sku: str, quantity: int, title: str | None = None) -> dict:
    return {
        "id": gid("LineItem", number), "sku": sku, "quantity": quantity,
        "title": title or f"Title {sku}", "variantTitle": None,
        "variant": {"id": gid("ProductVariant", number), "sku": sku,
                    "product": {"id": gid("Product", number)}},
    }


def parcel(
    number: int,
    parts: dict[int, int],
    status: str | None = "DELIVERED",
    *,
    awbs: tuple[str, ...] | None = None,
    delivered: str | None = NOON,
    events: tuple[tuple[str, str], ...] = (),
    state: str = "SUCCESS",
    created: str = "2026-11-08T04:00:00Z",
) -> dict:
    return {
        "id": gid("Fulfillment", number), "status": state, "displayStatus": status,
        "createdAt": created,
        "deliveredAt": delivered if status == "DELIVERED" else None,
        "trackingInfo": [{"number": a} for a in (awbs if awbs is not None else (f"A{number}",))],
        "fulfillmentLineItems": connection(
            [{"quantity": n, "lineItem": {"id": gid("LineItem", i)}} for i, n in parts.items()]
        ),
        "events": connection([{"status": s, "happenedAt": at} for s, at in events]),
    }


def order(
    number: str, lines: list[dict], parcels: list[dict], cancelled: str | None = None
) -> dict:
    return {
        "id": gid("Order", number), "name": f"#{number}",
        "createdAt": "2026-11-05T10:00:00Z", "cancelledAt": cancelled,
        "lineItems": connection(lines), "fulfillments": parcels,
    }


def shopify(*pages: list[dict], calls: list[dict] | None = None):
    async def execute(query: str, variables: dict) -> dict:
        if calls is not None:
            calls.append({"document": query, **variables})
        index = int(variables["after"] or 0)
        return {"orders": {
            "pageInfo": {"hasNextPage": index + 1 < len(pages), "endCursor": str(index + 1)},
            "edges": [{"node": copy.deepcopy(n)} for n in pages[index]],
        }}

    return execute


async def fetch(execute, since: date = date(2026, 11, 1), **kw):
    return await fetch_updated_orders(
        _TestSessionLocal, execute, since=since, pause_seconds=0, **kw
    )


async def load(*orders: dict):
    return await fetch(shopify(list(orders)))


async def report(db, start: date = DAY, end: date = DAY, **kw) -> dict:
    db.expire_all()
    return await build(db, date_from=start, date_to=end, **kw)


def quantities(data: dict) -> dict[str, int]:
    return {p["name"]: p["quantity"] for c in data["categories"] for p in c["products"]}


def counted(data: dict) -> dict[str, int]:
    return {name: n for name, n in quantities(data).items() if n}


def excluded(data: dict) -> list[tuple]:
    return sorted(
        (x["order_number"], x["sku"], x["quantity"], x["reason"])
        for x in data["exceptions"]["rows"]
    )


# ------------------------------------------------------------------ conversions
def test_every_conversion_is_the_approved_one():
    expected = {}
    for flavour in ("PN", "CR", "RG"):
        for size, n in ((60, 1), (120, 2), (180, 3)):
            expected[f"AW-HM-{flavour}-{size}"] = ("Outer", n)
    for stem in ("ARJ-PLS", "VJR-SKT", "AW-LC-TB", "AW-LD-TB", "AW-IC-TB", "AW-GF-CP",
                 "AW-CV-TB", "AW-BF-CP"):
        for size, n in ((30, 1), (60, 2), (90, 3)):
            expected[f"{stem}-{size}"] = ("Bottle", n)
    expected |= {
        "AW-HS-DP-30": ("Bottle", 1), "AW-HS-DP-60": ("Bottle", 2),
        "AW-DS-TB-20": ("Bottle", 1), "AW-DS-TB-40": ("Bottle", 2),
        "AW-DS-TB-60": ("Bottle", 3),
        "AW-SG-GM-30": ("Jar", 1), "AW-SG-GM-60": ("Jar", 2), "AW-SG-GM-90": ("Jar", 3),
        "AW-SG-GM-100": ("Jar", 1),
        "AW-BV-GM-30": ("Jar", 1), "AW-BV-GM-60": ("Jar", 2),
    }
    assert expected == SKU_UNITS


def test_products_are_exactly_the_ims_categories_page_products():
    ims = [
        (category, group["name"], [sku for sku, _ in group["skus"]])
        for category, groups in ims_catalog.CURATED_CATALOG.items()
        for group in groups
    ]
    retired = ims_catalog.RETIRED_SKUS
    listed = [
        (p.category, p.name, [s for s, _ in p.skus if s not in retired]) for p in PRODUCTS
    ]
    assert listed == ims
    assert {s for p in PRODUCTS for s, _ in p.skus if s in retired} == set(retired)


@pytest.mark.parametrize(
    ("sku", "packs", "product", "unit", "units"),
    [
        (PN120, 2, "Paan Flavour", "Outer", 4),
        (BF90, 3, "Brain Fuel Capsules", "Bottle", 9),
        (SG60, 4, "Sleep Gummies (30)", "Jar", 8),
        ("AW-SG-GM-100", 3, "Sleep Gummies (100)", "Jar", 3),
        ("AW-BV-GM-60", 1, "Beauty Gummies", "Jar", 2),
    ],
)
async def test_delivered_packs_become_units(db_session, sku, packs, product, unit, units):
    await load(order("AWL1", [line(1, sku, packs)], [parcel(1, {1: packs})]))

    data = await report(db_session)

    assert counted(data) == {product: units}
    assert [u for u in data["units"] if u["quantity"]] == [{"unit": unit, "quantity": units}]


def test_beauty_gummies_60_is_never_four_jars():
    """Regression: the old "2 Jars + 2 Jars" label was a past offer; a 60 pack is 2 jars."""
    from app.services.ims_delivered_products import LABEL_UNITS  # the RTO conversion

    assert SKU_UNITS["AW-BV-GM-30"] == ("Jar", 1)
    assert SKU_UNITS["AW-BV-GM-60"] == ("Jar", 2)
    assert LABEL_UNITS["AW-BV-GM-60"] == ("Jar", 2)
    assert LABEL_UNITS["AW-BV-GM-30"] == ("Jar", 1)
    beauty = next(p for p in PRODUCTS if p.name == "Beauty Gummies")
    assert dict(beauty.skus) == {"AW-BV-GM-30": 1, "AW-BV-GM-60": 2}
    assert 4 not in {n for _, n in beauty.skus}


async def test_beauty_gummies_six_30_packs_and_three_60_packs_are_12_jars(db_session):
    await load(
        order("AWL1", [line(1, "AW-BV-GM-30", 6)], [parcel(1, {1: 6})]),
        order("AWL2", [line(1, "AW-BV-GM-60", 3)], [parcel(2, {1: 3})]),
    )

    data = await report(db_session)

    beauty = next(
        p for c in data["categories"] for p in c["products"] if p["name"] == "Beauty Gummies"
    )
    assert beauty["quantity"] == 12  # 6 x 1 + 3 x 2, not 18
    assert {s["sku"]: (s["packs"], s["units"]) for s in beauty["skus"]} == {
        "AW-BV-GM-30": (6, 6), "AW-BV-GM-60": (3, 6)}
    assert [u for u in data["units"] if u["quantity"]] == [{"unit": "Jar", "quantity": 12}]

    book = load_workbook(BytesIO(to_xlsx(data)), read_only=True)
    rows = [r for r in book["Delivered Products"].iter_rows(values_only=True)
            if r[1] == "Beauty Gummies"]
    assert [(r[2], r[3]) for r in rows] == [(12, "Jar")]


async def test_orders_and_lines_add_up_and_units_stay_apart(db_session):
    paan = [
        order(f"AWL{n}", [line(1, PN120, 2)], [parcel(n, {1: 2}, awbs=(f"P{n}",))])
        for n in range(1, 6)
    ]
    mixed = order(
        "AWL9", [line(1, "AW-HM-PN-60", 1), line(2, BF90, 3), line(3, SG60, 4)],
        [parcel(9, {1: 1, 2: 3, 3: 4})],
    )
    await load(*paan, mixed)

    data = await report(db_session)

    assert counted(data) == {
        "Paan Flavour": 21,  # 5 orders x 2 packs x 2, plus 1
        "Brain Fuel Capsules": 9, "Sleep Gummies (30)": 8,
    }
    assert data["units"] == [
        {"unit": "Outer", "quantity": 21}, {"unit": "Bottle", "quantity": 9},
        {"unit": "Jar", "quantity": 8},
    ]
    assert data["orders"] == {"delivered": 6, "fulfillments": 6}
    [paan_row] = [p for c in data["categories"] for p in c["products"]
                  if p["name"] == "Paan Flavour"]
    assert {s["sku"]: (s["packs"], s["units"]) for s in paan_row["skus"]} == {
        "AW-HM-PN-60": (1, 1), PN120: (10, 20), "AW-HM-PN-180": (0, 0)}


async def test_every_product_is_listed_with_zero_when_nothing_was_delivered(db_session):
    data = await report(db_session)

    assert [c["category"] for c in data["categories"]] == [
        "Herbal Masala", "Ayurvedic Products", "Nutraceutical Products"]
    assert len(quantities(data)) == 16 and set(quantities(data).values()) == {0}
    assert data["exceptions"]["total"] == 0
    assert data["coverage"]["fetched"] is False


# --------------------------------------------------------------------- delivery
@pytest.mark.parametrize(
    "status",
    ["IN_TRANSIT", "OUT_FOR_DELIVERY", "ATTEMPTED_DELIVERY", "NOT_DELIVERED", "FAILURE",
     "CANCELED", "DELAYED", "PICKED_UP", "READY_FOR_PICKUP"],
)
async def test_other_courier_statuses_are_never_delivered(db_session, status):
    await load(order("AWL1", [line(1, PN120, 2)], [parcel(1, {1: 2}, status)]))

    data = await report(db_session, date(2026, 11, 1), date(2026, 11, 30))

    assert counted(data) == {} and excluded(data) == []


@pytest.mark.parametrize("status", ["FULFILLED", "MARKED_AS_FULFILLED", "CONFIRMED", None])
async def test_fulfilled_is_not_delivered_and_is_listed(db_session, status):
    await load(order("AWL1", [line(1, PN120, 2)], [parcel(1, {1: 2}, status)]))

    data = await report(db_session, date(2026, 11, 8), date(2026, 11, 8))

    assert counted(data) == {}
    assert excluded(data) == [("AWL1", PN120, 2, NO_STATUS)]
    assert excluded(await report(db_session)) == []  # fulfilled on another day


async def test_only_the_delivered_part_of_an_order_counts(db_session):
    lines = [line(1, PN120, 5), line(2, BF90, 2)]
    await load(order("AWL1", lines, [
        parcel(1, {1: 2}),
        parcel(2, {1: 3, 2: 2}, "IN_TRANSIT"),
        parcel(3, {2: 2}, "DELIVERED", state="CANCELLED"),
    ]))

    assert counted(await report(db_session)) == {"Paan Flavour": 4}


async def test_several_awbs_of_one_order_each_count_their_own_items(db_session):
    lines = [line(1, PN120, 5)]
    await load(order("AWL1", lines, [
        parcel(1, {1: 2}), parcel(2, {1: 3}, delivered="2026-11-11T06:00:00Z"),
    ]))

    assert counted(await report(db_session)) == {"Paan Flavour": 4}
    both = await report(db_session, DAY, date(2026, 11, 11))
    assert counted(both) == {"Paan Flavour": 10}
    assert both["orders"] == {"delivered": 1, "fulfillments": 2}


async def test_repeated_events_and_repeated_fulfilments_count_once(db_session):
    events = (
        ("DELIVERED", "2026-11-11T09:00:00Z"), ("DELIVERED", "2026-11-10T06:00:00Z"),
        ("IN_TRANSIT", "2026-11-09T06:00:00Z"),
    )
    one = parcel(1, {1: 2}, delivered=None, events=events)
    await load(order("AWL1", [line(1, PN120, 2)], [one, copy.deepcopy(one)]))

    assert counted(await report(db_session)) == {"Paan Flavour": 4}  # the first event's day
    assert counted(await report(db_session, date(2026, 11, 11), date(2026, 11, 11))) == {}


async def test_dates_follow_india_time_and_shopify_delivery_time_comes_first(db_session):
    await load(
        # 18:29:59 UTC is still the 10th in India; 18:30 UTC is the 11th.
        order("AWL1", [line(1, PN120, 1)],
              [parcel(1, {1: 1}, delivered="2026-11-10T18:29:59Z")]),
        order("AWL2", [line(1, BF90, 1)],
              [parcel(2, {1: 1}, delivered="2026-11-10T18:30:00Z",
                      events=(("DELIVERED", "2026-11-10T01:00:00Z"),))]),
    )

    assert counted(await report(db_session)) == {"Paan Flavour": 2}
    assert counted(await report(db_session, date(2026, 11, 11), date(2026, 11, 11))) == {
        "Brain Fuel Capsules": 3}
    with pytest.raises(ValidationError):
        await report(db_session, date(2026, 11, 11), DAY)


# ------------------------------------------------------------------- exceptions
async def test_unmapped_items_are_listed_with_quantities_never_guessed(db_session):
    custom = {**line(4, "", 3, "All Mix 30 Sachets"), "variant": None}
    lines = [
        line(1, "AW-HM-RG-100g", 5), line(2, "SHJT-VJR-1", 2, "Mardshakti  Kit"),
        line(3, "AW-HM-PN-21", 1, "Herbal Masala Bulk Order"), custom,
        line(5, "AW-BV-GM-90", 1), line(6, PN120, 1),
    ]
    await load(order("AWL1", lines, [parcel(1, {1: 5, 2: 2, 3: 1, 4: 3, 5: 1, 6: 1})]))

    data = await report(db_session)

    assert counted(data) == {"Paan Flavour": 2}
    assert excluded(data) == [
        ("AWL1", "", 3, NO_SKU),
        ("AWL1", "AW-BV-GM-90", 1, UNKNOWN_SKU),
        ("AWL1", "AW-HM-PN-21", 1, UNKNOWN_SKU),
        ("AWL1", "AW-HM-RG-100g", 5, UNKNOWN_SKU),
        ("AWL1", "SHJT-VJR-1", 2, BUNDLE),
    ]
    assert {r["reason"]: r["quantity"] for r in data["exceptions"]["reasons"]} == {
        UNKNOWN_SKU: 7, NO_SKU: 3, BUNDLE: 2}


async def test_unclear_deliveries_are_exceptions(db_session):
    one = [line(1, PN120, 2)]
    await load(
        order("AWL1", one, [parcel(1, {1: 2}, awbs=("X1", "X2"))]),
        order("AWL2", one, [parcel(2, {1: 2}, awbs=("SAME",))]),
        order("AWL3", one, [parcel(3, {1: 2}, "IN_TRANSIT", awbs=("SAME",))]),
        order("AWL4", one, [parcel(4, {1: 2})], cancelled="2026-11-09T00:00:00Z"),
        order("AWL5", one, [parcel(5, {1: 2}), parcel(6, {1: 1})]),
        order("AWL6", one, [parcel(7, {})]),
        order("AWL7", one, [parcel(8, {1: 2}, delivered=None)]),
    )

    data = await report(db_session)

    assert counted(data) == {}
    assert excluded(data) == [
        ("AWL1", PN120, 2, SEVERAL_AWBS),
        ("AWL2", PN120, 2, SHARED_AWB),
        ("AWL4", PN120, 2, CANCELLED_ORDER),
        ("AWL5", PN120, 3, OVER_ORDERED),
        ("AWL6", "", 0, NO_ITEMS),
    ]
    # No delivery time: listed when the order was created in the range.
    created = await report(db_session, date(2026, 11, 5), date(2026, 11, 5))
    assert excluded(created) == [("AWL7", PN120, 2, NO_TIME)]


# ------------------------------------------------------------------------ fetch
async def test_fetch_follows_every_page_of_orders_changed_since_a_date(db_session):
    calls: list[dict] = []
    pages = [
        [order(f"AWL{p}{n}", [line(1, PN120, 1)], [parcel(p * 10 + n, {1: 1})])
         for n in range(3)]
        for p in range(1, 4)
    ]
    # The same order can come back on a later page when it changes mid-fetch.
    pages[2].append(pages[0][0])

    result = await fetch(shopify(*pages, calls=calls))

    assert (result.pages, result.orders, result.incomplete, result.complete) == (3, 10, 0, True)
    assert [c["after"] for c in calls] == [None, "1", "2"]
    assert {c["document"] for c in calls} == {report_fetch.UPDATED_ORDERS}
    assert {c["query"] for c in calls} == {"updated_at:>='2026-11-01T00:00:00+05:30'"}
    assert await db_session.scalar(select(func.count()).select_from(CommerceOrderSnapshot)) == 9
    assert counted(await report(db_session)) == {"Paan Flavour": 18}
    [run] = (await db_session.execute(select(CourierFetchRun))).scalars().all()
    assert (run.provider, run.created_from, run.complete) == (
        "shopify_updated", date(2026, 11, 1), True)


def test_the_orders_query_asks_for_no_customer_data():
    for word in ("customer", "email", "phone", "address", "Price"):
        assert word not in report_fetch.UPDATED_ORDERS


async def test_long_orders_are_read_whole(db_session):
    node = order("AWL1", [line(1, PN120, 1)], [parcel(1, {1: 1}, delivered=None)])
    node["lineItems"]["pageInfo"] = {"hasNextPage": True, "endCursor": "L"}
    shipped = node["fulfillments"][0]["fulfillmentLineItems"]
    shipped["pageInfo"] = {"hasNextPage": True, "endCursor": "P"}
    node["fulfillments"][0]["events"] = connection(
        [{"status": "IN_TRANSIT", "happenedAt": "2026-11-09T00:00:00Z"}], more="E")
    asked: list[str] = []
    paged = shopify([node])

    async def execute(query: str, variables: dict) -> dict:
        if query == report_fetch.UPDATED_ORDERS:
            return await paged(query, variables)
        asked.append(variables["after"])
        if query == report_fetch.MORE_LINES:
            return {"order": {"lineItems": connection([line(2, BF90, 1)])}}
        if query == report_fetch.MORE_PARCEL_LINES:
            more = [{"quantity": 1, "lineItem": {"id": gid("LineItem", 2)}}]
            return {"fulfillment": {"fulfillmentLineItems": connection(more)}}
        assert query == report_fetch.MORE_EVENTS
        done = [{"status": "DELIVERED", "happenedAt": NOON}]
        return {"fulfillment": {"events": connection(done)}}

    result = await fetch(execute)

    assert (result.complete, result.stored, asked) == (True, 1, ["L", "P", "E"])
    assert counted(await report(db_session)) == {"Paan Flavour": 2, "Brain Fuel Capsules": 3}


async def test_more_fulfilments_than_one_reply_holds_are_all_read(db_session):
    parcels = [parcel(n, {1: 1}) for n in range(1, 13)]
    node = order("AWL1", [line(1, PN120, 12)], parcels[:10])
    paged = shopify([node])

    async def execute(query: str, variables: dict) -> dict:
        if query == report_fetch.UPDATED_ORDERS:
            return await paged(query, variables)
        assert query == report_fetch.ALL_FULFILMENTS
        return {"order": {"fulfillments": copy.deepcopy(parcels)}}

    await fetch(execute)

    assert counted(await report(db_session)) == {"Paan Flavour": 24}


async def test_a_throttled_page_is_asked_again_and_a_refusal_stops(db_session):
    node = order("AWL1", [line(1, PN120, 1)], [parcel(1, {1: 1})])
    paged = shopify([node], [order("AWL2", [line(1, PN120, 1)], [parcel(2, {1: 1})])])
    asked: list = []

    async def throttled(query: str, variables: dict) -> dict:
        asked.append(variables["after"])
        if len(asked) == 2:
            raise ShopifyApiError("slow down", error_type="http_429")
        return await paged(query, variables)

    assert (await fetch(throttled)).complete is True
    assert asked == [None, "1", "1"]

    async def refused(query: str, variables: dict) -> dict:
        raise ShopifyApiError("no", error_type="authentication_error")

    result = await fetch(refused, since=date(2026, 10, 1))
    assert result.complete is False and result.stopped_reason.startswith("authentication_error")
    # An unfinished run never extends what the report says it covers.
    cover = (await report(db_session))["coverage"]
    assert cover["covered_from"] == "2026-11-01"


async def test_a_run_cut_short_is_not_complete(db_session):
    pages = [[order(f"AWL{n}", [line(1, PN120, 1)], [parcel(n, {1: 1})])] for n in (1, 2)]

    result = await fetch(shopify(*pages), max_pages=1)

    assert result.complete is False
    assert (await report(db_session))["coverage"]["fetched"] is False


async def test_coverage_joins_overlapping_runs_and_restarts_after_a_gap(db_session):
    def run(since: date, began: datetime) -> CourierFetchRun:
        return CourierFetchRun(
            provider="shopify_updated", created_from=since, created_to=since,
            started_at=began, finished_at=began, complete=True,
        )

    db_session.add_all([
        run(date(2026, 10, 1), datetime(2026, 11, 5, 6, tzinfo=UTC)),
        run(date(2026, 11, 4), datetime(2026, 11, 12, 6, tzinfo=UTC)),
    ])
    await db_session.commit()

    cover = (await report(db_session))["coverage"]
    assert (cover["covered_from"], cover["covers_start"], cover["covers_end"]) == (
        "2026-10-01", True, True)
    assert cover["covered_until"] == "2026-11-12T11:30:00+05:30"
    last_day = (await report(db_session, DAY, date(2026, 11, 12)))["coverage"]
    assert last_day["covers_end"] is False

    db_session.add(run(date(2026, 11, 20), datetime(2026, 11, 22, 6, tzinfo=UTC)))
    await db_session.commit()
    cover = (await report(db_session))["coverage"]
    assert (cover["covered_from"], cover["covers_start"]) == ("2026-11-20", False)


# ------------------------------------------------------------------------ Excel
async def test_excel_has_the_two_sheets_and_changes_no_stock(db_session):
    await load(
        order("AWL1", [line(1, PN120, 2), line(2, "ODD", 4, "=HYPERLINK(1)")],
              [parcel(1, {1: 2, 2: 4})]),
    )
    ledger = select(func.count()).select_from(ImsLedger)
    before = await db_session.scalar(ledger)

    data = await report(db_session, full=True)
    book = load_workbook(BytesIO(to_xlsx(data)))

    assert book.sheetnames == ["Delivered Products", "Other SKUs", "Data Exceptions"]
    delivered = [list(r) for r in book["Delivered Products"].iter_rows(values_only=True)]
    assert delivered[0] == [
        "IMS Category", "IMS Product / Flavour", "Delivered Quantity", "Reporting Unit",
        "Selected Date Range"]
    products = delivered[1:17]
    assert [(r[0], r[1]) for r in products] == [(p.category, p.name) for p in PRODUCTS]
    assert products[0] == [
        "Herbal Masala", "Paan Flavour", 4, "Outer", "10-11-2026 to 10-11-2026"]
    assert [r[2] for r in products[1:]] == [0] * 15
    assert delivered[18][0].startswith("INCOMPLETE") is False
    sheet = book["Data Exceptions"]
    assert [c.value for c in sheet[1]] == [
        "Shopify Order Number", "SKU", "Product Name", "Quantity",
        "Reason for exclusion or mismatch"]
    assert [c.value for c in sheet[2]] == ["AWL1", "ODD", "=HYPERLINK(1)", 4, UNKNOWN_SKU]
    assert sheet["C2"].data_type == "s"  # never a formula
    assert await db_session.scalar(ledger) == before


# ----------------------------------------------------------------------- API
URL = "/api/v1/ims/delivery-report"


async def test_api_serves_shopify_deliveries_next_to_rto_and_needs_ims_read(
    db_session, client, make_authenticated_client
):
    await load(order("AWL1", [line(1, PN120, 2)], [parcel(1, {1: 2})]))
    query = {"date_from": DAY.isoformat(), "date_to": DAY.isoformat()}
    paths = [f"{URL}/delivered-products", f"{URL}/delivered-products/export"]
    for path in paths:
        assert (await client.get(path, params=query)).status_code == 401
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="o@x.com")
    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="r@x.com")
    for path in paths:
        assert (await outsider.get(path, params=query)).status_code == 403
    ledger = select(func.count()).select_from(ImsLedger)
    before = await db_session.scalar(ledger)

    body = (await reader.get(paths[0], params=query)).json()["data"]
    assert body["delivered"]["source"] == "Shopify"
    assert body["delivered"]["units"][0] == {"unit": "Outer", "quantity": 4}
    assert body["delivered"]["orders"] == {"delivered": 1, "fulfillments": 1}
    assert "shipments" not in body["delivered"]  # not the Shiprocket-based figures
    assert {"units", "categories", "shipments"} <= set(body["rto"])

    export = await reader.get(paths[1], params=query)
    assert export.status_code == 200
    assert "delivered-products_" in export.headers["content-disposition"]
    book = load_workbook(BytesIO(export.content))
    assert book.sheetnames == ["Delivered Products", "Other SKUs", "Data Exceptions"]
    assert [c.value for c in book["Delivered Products"][2]][:4] == [
        "Herbal Masala", "Paan Flavour", 4, "Outer"]
    assert await db_session.scalar(ledger) == before


async def test_unmigrated_database_gets_a_clear_503_not_a_500(
    db_session, client, make_authenticated_client, monkeypatch
):
    from app.api.v1.endpoints import ims_delivery_report as endpoint

    monkeypatch.setattr(endpoint, "_schema_ready", False)
    monkeypatch.setattr(endpoint, "REPORT_TABLES", (*endpoint.REPORT_TABLES, "not_a_real_table"))
    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="m@x.com")
    paths = [f"{URL}/delivered-products", f"{URL}/delivered-products/export",
             f"{URL}/rto-products/export"]
    for path in paths:  # authentication still comes first
        assert (await client.get(path)).status_code == 401
    for path in paths:
        response = await reader.get(path)
        assert response.status_code == 503
        assert "not been migrated" in response.json()["error"]["message"]
        assert response.json()["error"]["details"]["missing_tables"] == ["not_a_real_table"]
