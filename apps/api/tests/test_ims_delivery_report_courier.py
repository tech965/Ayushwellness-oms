"""Delivered & RTO Report fed by Shiprocket data: fetching, matching to OMS
orders, verification, exceptions. No network: a fake `get` answers like the
Shiprocket endpoints.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from io import BytesIO

import pytest
from app.core.timezone import ist_today
from app.integrations.shiprocket.errors import ShiprocketApiError
from app.integrations.shiprocket.report_fetch import (
    courier_time,
    fetch_orders,
    fetch_tracking,
    month_windows,
    snapshot_rows,
    tracking_dates,
)
from app.models.courier_snapshot import CourierFetchRun, CourierShipmentSnapshot
from app.models.ims import ImsBalance, ImsLedger
from app.models.ims_shipment_stock import ImsShipmentMovement
from app.models.order import Order
from app.models.shipment import Shipment, ShipmentEvent
from app.services.ims_delivery_report import DeliveryReport, to_xlsx
from openpyxl import load_workbook
from sqlalchemy import func, select

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import START, World, activate, hold_automatic_rto
from tests.test_ims_delivery_report import (
    assert_products_add_up,
    at,
    by_sku,
    dispatch,
    event,
    receive,
)

D = (START + timedelta(days=3)).date()


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)


@pytest.fixture
async def world(db_session) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=500)
    await w.item("SKU-B", stock=500)
    await w.approve("SKU-A", ("SKU-A", 1))
    await w.approve("SKU-B", ("SKU-B", 3))
    return w


# ----------------------------------------------------------------- fake courier
def stamp(day: date, clock: str = "12:00:00") -> str:
    return f"{day.isoformat()} {clock}"


def courier_order(
    number: str,
    awb: str,
    lines: list[tuple[str, int]],
    status: str = "DELIVERED",
    *,
    delivered: str = "",
    rto_delivered: str = "",
    rto_initiated: str = "",
    created: date | None = None,
    awbs: list[str] | None = None,
    is_return: int = 0,
) -> dict:
    """One `GET /orders` record, including customer fields that must be dropped."""
    created = created or D - timedelta(days=5)
    return {
        "id": abs(hash((number, awb))) % 10**9,
        "channel_order_id": number,
        "status": status,
        "created_at": f"{created.day} {created:%b %Y}, 10:00 AM",
        "is_return": is_return,
        "customer_name": "Private Person",
        "customer_phone": "9999999999",
        "customer_address": "1 Private Road",
        "products": [
            {"channel_sku": sku, "name": f"Courier {sku}", "quantity": n, "price": "10"}
            for sku, n in lines
        ],
        "shipments": [
            {
                "id": f"S-{a}", "awb": a, "delivered_date": delivered,
                "rto_delivered_date": rto_delivered, "rto_initiated_date": rto_initiated,
            }
            for a in (awbs or [awb])
        ],
    }


class FakeShiprocket:
    def __init__(self, orders: list[dict], tracking: dict | None = None, fail_on_page=None):
        self.orders, self.tracking, self.fail_on_page = orders, tracking or {}, fail_on_page
        self.calls: list[tuple[str, dict]] = []

    async def get(self, path: str, params: dict):
        self.calls.append((path, dict(params)))
        if path.startswith("/courier/track/awb/"):
            awb = path.rsplit("/", 1)[1]
            found = self.tracking.get(awb, [])
            if isinstance(found, Exception):
                raise found
            return {"tracking_data": {"shipment_track_activities": [
                {"sr-status-label": label, "date": when} for label, when in found]}}
        assert path == "/orders"
        if self.fail_on_page == params["page"]:
            raise ShiprocketApiError("denied", error_type="authentication_error")
        lo, hi = (date.fromisoformat(params[k]) for k in ("from", "to"))
        mine = [
            o for o in self.orders
            if lo <= datetime.strptime(o["created_at"], "%d %b %Y, %I:%M %p").date() <= hi
        ]
        size, page = params["per_page"], params["page"]
        return {
            "data": mine[(page - 1) * size : page * size],
            "meta": {"pagination": {
                "total": len(mine), "total_pages": max(1, -(-len(mine) // size))}},
        }


async def load(*orders: dict, per_page: int = 200, tracking: dict | None = None) -> FakeShiprocket:
    fake = FakeShiprocket(list(orders), tracking)
    await fetch_orders(
        _TestSessionLocal, fake.get, D - timedelta(days=90), ist_today(),
        per_page=per_page, pause_seconds=0,
    )
    if tracking is not None:
        await fetch_tracking(
            _TestSessionLocal, fake.get, D - timedelta(days=5), ist_today(), pause_seconds=0
        )
    return fake


async def historical(w: World, *lines: tuple[str, int], shipment: bool = False):
    """An OMS order (as synced), optionally with its OMS shipment record."""
    order_id, _ = await w.order(*lines)
    number = (await w.db.get(Order, order_id)).order_number.lstrip("#")
    awb = f"AWB{uuid.uuid4().hex[:10].upper()}"
    if shipment:
        await w.shipment(order_id, awb)
    return order_id, number, awb


async def report(w: World, start: date = D, end: date | None = None, **kw) -> dict:
    w.db.expire_all()
    return await DeliveryReport(w.db).build(date_from=start, date_to=end or ist_today(), **kw)


async def stock_state(w: World) -> tuple:
    return (
        await w.db.scalar(select(func.count()).select_from(ImsLedger)),
        await w.db.scalar(select(func.sum(ImsBalance.quantity))),
        await w.db.scalar(select(func.count()).select_from(ImsShipmentMovement)),
        await w.db.scalar(select(func.count()).select_from(Shipment)),
        await w.db.scalar(select(func.count()).select_from(ShipmentEvent)),
    )


# ------------------------------------------------------------------- fetching
def test_courier_times_are_ist_and_blank_dates_stay_empty():
    assert courier_time("2026-11-30 23:59:59") == datetime(2026, 11, 30, 18, 29, 59, tzinfo=UTC)
    assert courier_time("01-12-2026 00:00:00") == datetime(2026, 11, 30, 18, 30, tzinfo=UTC)
    assert courier_time("1 Dec 2026, 10:23 AM") == datetime(2026, 12, 1, 4, 53, tzinfo=UTC)
    for blank in (None, "", "0000-00-00 00:00:00", "NA", "not a date"):
        assert courier_time(blank) is None


def test_months_are_fetched_one_by_one():
    assert list(month_windows(date(2026, 10, 15), date(2026, 12, 1))) == [
        (date(2026, 10, 15), date(2026, 10, 31)),
        (date(2026, 11, 1), date(2026, 11, 30)),
        (date(2026, 12, 1), date(2026, 12, 1)),
    ]


def test_tracking_uses_the_first_delivered_scan_only():
    body = {"tracking_data": {"shipment_track_activities": [
        {"sr-status-label": "OUT FOR DELIVERY", "date": "2026-11-01 09:00:00"},
        {"sr-status-label": "UNDELIVERED", "date": "2026-11-01 18:00:00"},
        {"sr-status-label": "DELIVERED", "date": "2026-11-03 10:00:00"},
        {"sr-status-label": "DELIVERED", "date": "2026-11-02 10:00:00"},
        {"sr-status-label": "DELIVERED", "date": "2026-11-02 10:00:00"},
        {"sr-status-label": "RTO IN TRANSIT", "date": "2026-11-04 10:00:00"},
        {"sr-status-label": "RTO_DELIVERED", "date": "2026-11-09 10:00:00"},
    ]}}
    delivered, returned = tracking_dates(body)
    assert delivered == courier_time("2026-11-02 10:00:00")
    assert returned == courier_time("2026-11-09 10:00:00")
    assert tracking_dates({"tracking_data": {}}) == (None, None)


def test_only_shipment_facts_are_kept_from_an_order():
    [row] = snapshot_rows(courier_order("N1", "AWB1", [("SKU-A", 2)], delivered=stamp(D)))
    assert row["lines"] == [{"sku": "SKU-A", "name": "Courier SKU-A", "quantity": 2}]
    assert "Private" not in str(row) and "9999999999" not in str(row)
    assert not {c.name for c in CourierShipmentSnapshot.__table__.columns} & {
        "customer_name", "customer_phone", "customer_address", "raw_payload"}


async def test_every_page_is_fetched_and_refetching_adds_nothing(db_session):
    orders = [
        courier_order(f"N{i}", f"AWB{i}", [("SKU-A", 1)], delivered=stamp(D)) for i in range(7)
    ]
    fake = FakeShiprocket(orders)
    window = (D - timedelta(days=5), D - timedelta(days=5))

    first = await fetch_orders(
        _TestSessionLocal, fake.get, *window, per_page=3, pause_seconds=0)
    again = await fetch_orders(
        _TestSessionLocal, fake.get, *window, per_page=3, pause_seconds=0)

    assert (first.pages, first.orders_read, first.complete) == (3, 7, True)
    assert again.orders_read == 7
    assert [c[1]["page"] for c in fake.calls] == [1, 2, 3, 1, 2, 3]
    count = await db_session.scalar(select(func.count()).select_from(CourierShipmentSnapshot))
    assert count == 7
    runs = (await db_session.execute(select(CourierFetchRun))).scalars().all()
    assert [(r.pages, r.total_pages, r.orders_reported, r.orders_read, r.complete)
            for r in runs] == [(3, 3, 7, 7, True)] * 2


async def test_a_refused_page_leaves_the_window_incomplete(db_session, world: World):
    orders = [courier_order(f"N{i}", f"AWB{i}", [("SKU-A", 1)]) for i in range(5)]
    fake = FakeShiprocket(orders, fail_on_page=2)

    result = await fetch_orders(
        _TestSessionLocal, fake.get, D - timedelta(days=90), ist_today(),
        per_page=2, pause_seconds=0)

    assert result.complete is False and result.stopped_reason == "authentication_error"
    coverage = (await report(world))["courier"]["coverage"]
    assert coverage["covers_range"] is False and coverage["incomplete_windows"] == 1


async def test_tracking_is_resumable_and_stops_on_refusal(db_session):
    orders = [
        courier_order(f"N{i}", f"AWB{i}", [("SKU-A", 1)], delivered=stamp(D)) for i in range(3)
    ]
    await load(*orders)
    fake = FakeShiprocket([], {"AWB0": [("DELIVERED", stamp(D))]})
    first = await fetch_tracking(
        _TestSessionLocal, fake.get, D, D, limit=2, pause_seconds=0)
    second = await fetch_tracking(_TestSessionLocal, fake.get, D, D, pause_seconds=0)
    assert (first.checked, second.targets, second.checked) == (2, 1, 1)
    assert first.with_event == 1 and first.without_event == 1

    await load(courier_order("N9", "AWB9", [("SKU-A", 1)], delivered=stamp(D)))
    fake.tracking["AWB9"] = ShiprocketApiError("no", error_type="authorization_error")
    refused = await fetch_tracking(_TestSessionLocal, fake.get, D, D, pause_seconds=0)
    assert (refused.checked, refused.stopped_reason) == (0, "authorization_error")


# ------------------------------------------------------------------ the report
async def test_historical_delivery_verified_by_both_is_counted_without_a_deduction(
    world: World,
):
    _, number, awb = await historical(world, ("SKU-A", 2), ("SKU-B", 4))  # two products
    await load(courier_order(
        number, awb, [("SKU-A", 2), ("SKU-B", 4)], delivered=stamp(D)))
    before = await stock_state(world)

    data = await report(world, include_audit=True)

    rows = by_sku(data)
    assert (rows["SKU-A"]["delivered"], rows["SKU-A"]["delivered_no_deduction"]) == (2, 2)
    assert (rows["SKU-B"]["delivered"], rows["SKU-B"]["delivered_packs"]) == (12, 4)
    assert data["shipments"]["delivered_without_deduction"] == 1
    assert data["shipments"]["delivered_with_deduction"] == 0
    assert {(a["basis"], a["deduction"], a["date_source"]) for a in data["audit"]} == {
        ("Shiprocket and OMS order agree, no deduction", "Missing", "Shiprocket order list")}
    assert data["courier"]["matched"] == {
        "delivered": 1, "rto_delivered": 0, "unmatched_awbs": 0}
    for rec in data["reconciliation"]["rows"]:
        assert rec["delivered"] == 0 and rec["ledger_delivered_deductions"] == 0
        assert rec["delivered_without_deduction"] > 0 and rec["matched"]
    # Nothing was deducted, created or back-filled.
    assert await stock_state(world) == before
    assert_products_add_up(data)


async def test_multiple_awbs_for_one_order_are_never_split_by_guessing(world: World):
    order_id, number, first = await historical(world, ("SKU-A", 5), shipment=True)
    second = f"{first}-2"
    await world.shipment(order_id, second)
    await load(courier_order(
        number, first, [("SKU-A", 5)], delivered=stamp(D), awbs=[first, second]))

    data = await report(world)

    assert data["rows"] == [] and data["shipments"]["delivered_incomplete"] == 2
    assert [(i["code"], i["shipments"]) for i in data["incomplete"]] == [("split_order", 2)]
    # The courier's order lines are not counted once per AWB either.
    assert data["courier"]["skus"] == []
    assert data["courier"]["parcels"]["split_orders_without_pack_counts"] == 2


async def test_confirmed_contents_count_each_awb_of_a_split_order(world: World):
    order_id, rows = await world.order(("SKU-A", 5))
    first_id, first = await world.shipment(order_id)
    second_id, second = await world.shipment(order_id)
    await world.confirm(first_id, {rows["SKU-A"]: 2})
    await world.confirm(second_id, {rows["SKU-A"]: 3})
    number = (await world.db.get(Order, order_id)).order_number
    await load(
        courier_order(number, first, [("SKU-A", 5)], delivered=stamp(D)),
        courier_order(number, second, [("SKU-A", 5)], delivered=stamp(D)),
    )

    data = await report(world)

    assert by_sku(data)["SKU-A"]["delivered"] == 5  # 2 + 3, not 10
    assert data["shipments"]["delivered_without_deduction"] == 2


async def test_exceptions_unmatched_mismatch_and_missing_mapping(world: World):
    _, mismatch, awb_m = await historical(world, ("SKU-A", 2))
    await world.item("SKU-X", stock=1)
    _, unmapped, awb_u = await historical(world, ("SKU-X", 3))
    await load(
        courier_order("NOT-IN-OMS", "AWB-NONE", [("AW-HM-PN-60", 4)], delivered=stamp(D)),
        courier_order(mismatch, awb_m, [("SKU-A", 1)], delivered=stamp(D)),
        courier_order(unmapped, awb_u, [("SKU-X", 3)], delivered=stamp(D)),
    )

    data = await report(world, include_audit=True)

    assert data["rows"] == [] and data["units"] == []
    assert {i["code"]: (i["shipments"], i["packs"]) for i in data["incomplete"]} == {
        "unmatched_order": (1, 4), "contents_mismatch": (1, 1), "sku_not_approved": (1, 3)}
    assert data["exceptions_total"] == 3
    unmatched = next(e for e in data["exceptions"] if e["code"] == "unmatched_order")
    assert (unmatched["awb"], unmatched["order_number"], unmatched["contents"]) == (
        "AWB-NONE", "NOT-IN-OMS", "AW-HM-PN-60 × 4")
    assert data["courier"]["matched"]["unmatched_awbs"] == 1
    packs = {r["sku"]: r for r in data["courier"]["skus"]}
    assert packs["AW-HM-PN-60"]["product"] == "Herbal Masala — Paan Flavour"
    assert (packs["AW-HM-PN-60"]["delivered_packs"],
            packs["AW-HM-PN-60"]["verified_delivered_packs"]) == (4, 0)
    assert packs["SKU-X"]["approved_conversion"] is False
    assert data["courier"]["skus_without_conversion"] == 2


async def test_pack_sizes_of_historical_orders_combine_under_the_product(world: World):
    await world.item("PACK-30", product="p-pack")
    await world.item("PACK-60", product="p-pack")
    await world.approve("PACK-30", ("PACK-30", 1))
    await world.approve("PACK-60", ("PACK-30", 2))
    orders = []
    for sku, quantity in (("PACK-30", 2), ("PACK-60", 3)):
        _, number, awb = await historical(world, (sku, quantity))
        orders.append(courier_order(number, awb, [(sku, quantity)], delivered=stamp(D)))
    await load(*orders)

    data = await report(world)

    [product] = data["products"]
    assert (product["delivered"], product["delivered_no_deduction"]) == (8, 8)
    assert product["skus"] == ["PACK-30", "PACK-60"]
    assert_products_add_up(data)


async def test_a_deducted_parcel_in_both_sources_is_counted_once(world: World):
    shipment_id, awb = await world.parcel(quantity=3)
    await dispatch(world, awb)
    await event(world, awb, "DELIVERED", at(D))
    number = (await world.db.get(Order, (await world.db.get(Shipment, shipment_id)).order_id)
              ).order_number
    later = D + timedelta(days=1)
    await load(
        courier_order(number, awb, [("SKU-A", 3)], delivered=stamp(later)),
        tracking={awb: [("DELIVERED", stamp(D)), ("DELIVERED", stamp(D))]},
    )

    data = await report(world)

    [row] = data["rows"]
    assert (row["delivered"], row["delivered_no_deduction"]) == (3, 0)
    assert data["shipments"]["delivered_with_deduction"] == 1
    assert [d["date"] for d in data["daily"]] == [D.isoformat()]
    assert data["courier"]["parcels"]["delivered"] == 1
    # The list's later date never counts the parcel again on that day.
    assert (await report(world, later))["rows"] == []
    assert data["reconciliation"]["mismatches"] == 0


async def test_tracking_dates_beat_the_order_list_at_the_ist_boundary(world: World):
    _, number, awb = await historical(world, ("SKU-A", 1))
    await load(
        courier_order(number, awb, [("SKU-A", 1)], delivered=stamp(D + timedelta(days=1))),
        tracking={awb: [("DELIVERED", stamp(D, "23:59:59"))]},
    )

    on_day = await report(world, D, D)
    assert on_day["units"][0]["delivered"] == 1
    assert on_day["courier"]["date_sources"] == {"tracking": 1}
    assert on_day["courier"]["date_disagreements"] == 1
    next_day = await report(world, D + timedelta(days=1), D + timedelta(days=1))
    assert next_day["rows"] == []


async def test_historical_rto_awaits_receipt_and_partial_receipt_still_counts(world: World):
    _, number, awb = await historical(world, ("SKU-A", 4))
    shipment_id, deducted = await world.parcel(quantity=5)
    await dispatch(world, deducted)
    await event(world, deducted, "RTO DELIVERED", at(D))
    await receive(world, shipment_id, SKU_A=(3, 1))
    await load(courier_order(
        number, awb, [("SKU-A", 4)], "RTO DELIVERED", rto_delivered=stamp(D),
        rto_initiated=stamp(D - timedelta(days=2))))
    before = await stock_state(world)

    data = await report(world)

    [row] = data["rows"]
    assert (row["delivered"], row["rto_sellable"], row["rto_damaged"], row["rto_missing"]) == (
        0, 3, 1, 1)
    assert (row["rto_received"], row["awaiting_receipt"]) == (4, 4)
    assert data["shipments"]["courier_rto_delivered"] == 2
    assert await stock_state(world) == before


async def test_in_progress_cancelled_and_customer_returns(world: World):
    created = D - timedelta(days=1)
    await load(
        courier_order("A", "AWB-A", [("SKU-A", 1)], "RTO IN TRANSIT",
                      rto_initiated=stamp(D), created=created),
        courier_order("B", "AWB-B", [("SKU-A", 2)], "CANCELED", created=D),
        courier_order("C", "AWB-C", [("SKU-A", 9)], delivered=stamp(D), is_return=1),
        courier_order("E", "AWB-E", [("SKU-A", 7)], "NEW", created=D),
    )

    data = await report(world)

    parcels = data["courier"]["parcels"]
    assert (parcels["rto_in_progress"], parcels["cancelled"], parcels["delivered"]) == (1, 1, 0)
    [sku] = data["courier"]["skus"]
    assert (sku["rto_in_progress_packs"], sku["cancelled_packs"], sku["delivered_packs"]) == (
        1, 2, 0)


async def test_a_returned_parcel_is_not_delivered_because_the_list_has_a_date(world: World):
    _, number, awb = await historical(world, ("SKU-A", 2))
    await load(courier_order(
        number, awb, [("SKU-A", 2)], "RTO DELIVERED", delivered=stamp(D),
        rto_delivered=stamp(D + timedelta(days=1))))

    data = await report(world)

    assert data["courier"]["parcels"] == {
        **data["courier"]["parcels"], "delivered": 0, "rto_delivered": 1}
    assert data["units"][0]["delivered"] == 0 and data["units"][0]["awaiting_receipt"] == 2


async def test_coverage_says_when_the_range_was_not_fully_fetched(world: World):
    assert (await report(world))["courier"]["coverage"]["fetched"] is False
    await load()
    assert (await report(world))["courier"]["coverage"]["covers_range"] is True
    early = await report(world, D - timedelta(days=60), D)
    assert early["courier"]["coverage"]["covers_range"] is False


async def test_excel_has_courier_packs_and_every_exception(world: World, monkeypatch):
    monkeypatch.setattr("app.services.ims_delivery_report.EXCEPTION_PREVIEW", 2)
    await load(*(
        courier_order(f"X{i}", f"AWB-X{i}", [("AW-HM-PN-60", 1)], delivered=stamp(D))
        for i in range(5)))
    preview = await report(world)
    assert (len(preview["exceptions"]), preview["exceptions_total"]) == (2, 5)

    book = load_workbook(BytesIO(to_xlsx(await report(world, full_exceptions=True))))

    assert book.sheetnames == [
        "Monthly Summary", "Product Summary", "SKU Breakdown", "Daily Summary",
        "Warehouse 402 Reconciliation", "Shiprocket SKU Packs", "Exceptions"]
    text = [str(c) for row in book["Exceptions"].iter_rows(values_only=True) for c in row]
    assert {f"AWB-X{i}" for i in range(5)} <= set(text)
    packs = [r for r in book["Shiprocket SKU Packs"].iter_rows(values_only=True)
             if r[1] == "AW-HM-PN-60"]
    assert packs[0][2] == 5 and packs[0][-1] == "MISSING"
