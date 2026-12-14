"""Monthly Order Cohort report: IST month boundaries, SKU conversions, the delivery status
mapping, quantity reconciliation, exceptions, the API and the Excel export. No network, and the
report never writes to inventory."""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from io import BytesIO

import pytest
from app.core.exceptions import ValidationError
from app.models.commerce_snapshot import CommerceOrderSnapshot
from app.models.courier_snapshot import CourierShipmentSnapshot
from app.models.ims import ImsBalance, ImsLedger
from app.services import ims_order_cohort as oc
from app.services.ims_shopify_delivered import PRODUCTS, SKU_UNITS
from openpyxl import load_workbook
from sqlalchemy import func, select

from tests.ims_shipment_stock_helpers import World

pytestmark = pytest.mark.asyncio

PN60, PN120, PN180 = "AW-HM-PN-60", "AW-HM-PN-120", "AW-HM-PN-180"
BF90, SG60, BV30, BV60 = "AW-BF-CP-90", "AW-SG-GM-60", "AW-BV-GM-30", "AW-BV-GM-60"
IST = timedelta(hours=5, minutes=30)


def ist(y: int, m: int, d: int, h: int = 12, mi: int = 0, s: int = 0) -> datetime:
    """An IST wall-clock moment as the UTC instant the database stores."""
    return (datetime(y, m, d, h, mi, s) - IST).replace(tzinfo=UTC)


NOV5 = ist(2026, 11, 5, 10)


@pytest.fixture(autouse=True)
def _fresh_cache():
    oc.clear_cache()
    yield
    oc.clear_cache()


# ----------------------------------------------------------------------------- builders
def line(n: int, sku: str, quantity: int, title: str | None = None) -> dict:
    return {
        "line_id": f"L{n}",
        "title": title or f"Item {sku}",
        "quantity": quantity,
        "product_id": "p",
        "variant_id": "v",
        "sku": sku,
        "variant_title": None,
    }


def parcel(
    pid: str,
    parts: dict[int, int],
    status: str = "DELIVERED",
    *,
    awbs=None,
    delivered: str | None = None,
    state: str = "SUCCESS",
) -> dict:
    return {
        "id": pid,
        "status": state,
        "display_status": status,
        "created_at": "2026-11-06T04:00:00Z",
        "delivered_at": delivered
        if delivered is not None
        else ("2026-11-09T06:30:00Z" if status == "DELIVERED" else None),
        "delivered_event_at": None,
        "tracking": list(awbs) if awbs is not None else [f"AWB-{pid}"],
        "lines": [{"line_id": f"L{k}", "quantity": v} for k, v in parts.items()],
    }


async def put(db, number: str, created: datetime, lines: list[dict], parcels=(), cancelled=None):
    db.add(
        CommerceOrderSnapshot(
            id=uuid.uuid4(),
            provider="shopify",
            external_order_id=f"gid-{number}",
            order_number=number,
            order_created_at=created,
            cancelled_at=cancelled,
            lines=lines,
            fulfillments=list(parcels),
            fetched_at=datetime.now(UTC),
        )
    )
    await db.commit()


async def ship(
    db,
    awb: str | None,
    number: str,
    status: str,
    *,
    is_return: bool = False,
    checked=None,
    rto_delivered=None,
):
    db.add(
        CourierShipmentSnapshot(
            id=uuid.uuid4(),
            provider="shiprocket",
            external_shipment_id=f"S-{uuid.uuid4().hex[:8]}",
            external_order_id="1",
            channel_order_id=number,
            awb=awb,
            order_status=status,
            shipments_in_order=1,
            is_return=is_return,
            tracking_checked_at=checked,
            rto_delivered_at=rto_delivered,
            lines=[],
            fetched_at=datetime.now(UTC),
        )
    )
    await db.commit()


async def report(db, month: str = "2026-11", **kw) -> dict:
    db.expire_all()
    return await oc.build(db, month, full=kw.pop("full", True), **kw)


def one(rep: dict, number: str) -> dict:
    return next(o for o in rep["orders"]["rows"] if o["order_number"] == number)


def product(rep: dict, name: str) -> dict:
    return next(p for c in rep["categories"] for p in c["products"] if p["name"] == name)


# ================================================================ 1-4: the cohort and IST edges
async def test_every_order_placed_in_the_month_is_included_and_the_cohort_is_fixed(db_session):
    await put(db_session, "N1", ist(2026, 11, 3), [line(1, PN60, 1)], [parcel("p1", {1: 1})])
    # placed 29 Nov, delivered in December: still a November order
    await put(
        db_session,
        "N2",
        ist(2026, 11, 29, 23),
        [line(1, PN60, 1)],
        [parcel("p2", {1: 1}, delivered="2026-12-03T06:00:00Z")],
    )
    # placed in October, delivered in November: NOT a November order
    await put(
        db_session,
        "O1",
        ist(2026, 10, 30),
        [line(1, PN60, 1)],
        [parcel("p3", {1: 1}, delivered="2026-11-02T06:00:00Z")],
    )
    await put(db_session, "D1", ist(2026, 12, 2), [line(1, PN60, 1)], [parcel("p4", {1: 1})])

    nov = await report(db_session)
    assert sorted(o["order_number"] for o in nov["orders"]["rows"]) == ["N1", "N2"]
    assert nov["orders_total"] == 2 and nov["statuses"][oc.DELIVERED] == 2
    assert one(nov, "N2")["status"] == oc.DELIVERED  # delivered in December, kept in November
    assert (await report(db_session, "2026-10"))["orders_total"] == 1
    assert (await report(db_session, "2026-12"))["orders_total"] == 1


@pytest.mark.parametrize(
    ("placed_utc", "month"),
    [
        (datetime(2026, 10, 31, 18, 29, 59, tzinfo=UTC), "2026-10"),  # 23:59:59 IST on 31 Oct
        (datetime(2026, 10, 31, 18, 30, 0, tzinfo=UTC), "2026-11"),  # 00:00:00 IST on 1 Nov
        (datetime(2026, 11, 30, 18, 29, 59, tzinfo=UTC), "2026-11"),  # 23:59:59 IST on 30 Nov
        (datetime(2026, 11, 30, 18, 30, 0, tzinfo=UTC), "2026-12"),  # 00:00:00 IST on 1 Dec
    ],
)
async def test_the_ist_month_boundaries_are_exact(db_session, placed_utc, month):
    await put(db_session, "EDGE", placed_utc, [line(1, PN60, 1)])
    for m in ("2026-10", "2026-11", "2026-12"):
        assert (await report(db_session, m))["orders_total"] == (1 if m == month else 0), m


def test_month_bounds_convert_ist_to_utc_and_roll_over_the_year():
    start, end, first, last = oc.month_bounds(2026, 11)
    assert (start, end) == (
        datetime(2026, 10, 31, 18, 30, tzinfo=UTC),
        datetime(2026, 11, 30, 18, 30, tzinfo=UTC),
    )
    assert (first, last) == (date(2026, 11, 1), date(2026, 11, 30))
    start, end, _, last = oc.month_bounds(2026, 12)
    assert end == datetime(2026, 12, 31, 18, 30, tzinfo=UTC) and last == date(2026, 12, 31)
    assert oc.month_bounds(2027, 1)[0] == end


@pytest.mark.parametrize("bad", ["2026", "2026-13", "nov", "2026-00", "1999-01", "2026-1-1"])
async def test_a_bad_month_is_refused(db_session, bad):
    with pytest.raises(ValidationError):
        await oc.build(db_session, bad)


# ================================================================ 5-7: lines and conversions
async def test_a_multi_sku_order_is_counted_once_with_every_line_converted(db_session):
    await put(
        db_session,
        "M1",
        NOV5,
        [line(1, PN120, 2), line(2, BF90, 3), line(3, SG60, 4)],
        [parcel("p1", {1: 2, 2: 3, 3: 4})],
    )
    rep = await report(db_session)
    assert rep["orders_total"] == 1 and rep["statuses"][oc.DELIVERED] == 1
    assert product(rep, "Paan Flavour")[oc.DELIVERED] == 4  # 2 x AW-HM-PN-120 = 4 Outer
    assert product(rep, "Brain Fuel Capsules")[oc.DELIVERED] == 9  # 3 x AW-BF-CP-90
    assert product(rep, "Sleep Gummies (30)")[oc.DELIVERED] == 8  # 4 x AW-SG-GM-60
    units = rep["unit_totals"]
    assert (units["Outer"]["ordered"], units["Bottle"]["ordered"], units["Jar"]["ordered"]) == (
        4,
        9,
        8,
    )


@pytest.mark.parametrize(
    ("sku", "packs", "unit", "units"),
    [
        (PN60, 3, "Outer", 3),
        (PN120, 3, "Outer", 6),
        (PN180, 2, "Outer", 6),
        ("ARJ-PLS-60", 5, "Bottle", 10),
        ("AW-HS-DP-60", 2, "Bottle", 4),
        ("AW-DS-TB-40", 3, "Bottle", 6),
        (BV30, 6, "Jar", 6),
        (BV60, 3, "Jar", 6),
        (SG60, 1, "Jar", 2),
    ],
)
async def test_every_pack_converts_with_the_verified_rule_and_units_stay_apart(
    db_session, sku, packs, unit, units
):
    await put(db_session, "C1", NOV5, [line(1, sku, packs)], [parcel("p1", {1: packs})])
    rep = await report(db_session)
    totals = rep["unit_totals"]
    assert totals[unit]["ordered"] == units and totals[unit][oc.DELIVERED] == units
    assert all(totals[u]["ordered"] == 0 for u in ("Outer", "Bottle", "Jar") if u != unit)


async def test_beauty_gummies_60_pack_is_two_jars_never_four(db_session):
    assert SKU_UNITS[BV60] == ("Jar", 2) and SKU_UNITS[BV30] == ("Jar", 1)
    await put(db_session, "B1", NOV5, [line(1, BV30, 6)], [parcel("p1", {1: 6})])
    await put(db_session, "B2", NOV5, [line(1, BV60, 3)], [parcel("p2", {1: 3})])
    rep = await report(db_session)
    beauty = product(rep, "Beauty Gummies")
    assert beauty["ordered"] == 12 and beauty[oc.DELIVERED] == 12  # 6 + 3 x 2, not 18
    cell = next(s for s in beauty["skus"] if s["sku"] == BV60)
    assert (cell["packs_ordered"], cell["units_per_pack"], cell["ordered"]) == (3, 2, 6)
    assert one(rep, "B2")["lines"][0]["ordered_units"] == 6


async def test_the_conversion_table_is_the_verified_one_and_all_16_products_always_appear(
    db_session,
):
    rep = await report(db_session)  # an empty month
    listed = [p["name"] for c in rep["categories"] for p in c["products"]]
    assert listed == [p.name for p in PRODUCTS] and len(listed) == 16
    assert all(p["ordered"] == 0 for c in rep["categories"] for p in c["products"])
    assert [c["category"] for c in rep["categories"]] == [
        "Herbal Masala",
        "Ayurvedic Products",
        "Nutraceutical Products",
    ]
    assert rep["orders_total"] == 0 and sum(rep["statuses"].values()) == 0
    assert len(rep["daily"]) == 30  # every day of November, all zero


# ================================================================ 8-10: partial, AWBs, repeats
async def test_partial_delivery_splits_delivered_and_remaining_by_line_and_order(db_session):
    await put(
        db_session,
        "P1",
        NOV5,
        [line(1, PN60, 4), line(2, BF90, 2)],
        [parcel("p1", {1: 4}, "DELIVERED"), parcel("p2", {2: 2}, "IN_TRANSIT")],
    )
    rep = await report(db_session)
    order = one(rep, "P1")
    assert order["status"] == oc.PARTIAL and rep["statuses"][oc.PARTIAL] == 1
    paan = next(x for x in order["lines"] if x["sku"] == PN60)
    bf = next(x for x in order["lines"] if x["sku"] == BF90)
    assert (paan["delivered_packs"], paan["remaining_packs"], paan["status"]) == (
        4,
        0,
        oc.DELIVERED,
    )
    assert (bf["delivered_packs"], bf["remaining_packs"], bf["remaining_units"]) == (0, 2, 6)
    assert product(rep, "Brain Fuel Capsules")[oc.IN_TRANSIT] == 6


async def test_a_line_split_across_two_parcels_counts_each_part_once(db_session):
    await put(
        db_session,
        "S1",
        NOV5,
        [line(1, PN60, 5)],
        [parcel("p1", {1: 3}, "DELIVERED"), parcel("p2", {1: 2}, "OUT_FOR_DELIVERY")],
    )
    rep = await report(db_session)
    p = product(rep, "Paan Flavour")
    assert (p["ordered"], p[oc.DELIVERED], p[oc.OFD], p["remaining"]) == (5, 3, 2, 2)
    assert one(rep, "S1")["status"] == oc.PARTIAL


async def test_several_awbs_and_repeated_events_never_duplicate_quantities(db_session):
    same = parcel("dup", {1: 2}, "DELIVERED")
    await put(
        db_session, "R1", NOV5, [line(1, PN60, 2)], [same, dict(same), dict(same)]
    )  # a replayed webhook
    await put(
        db_session,
        "R2",
        NOV5,
        [line(1, PN60, 2)],
        [parcel("x1", {1: 2}, "DELIVERED", awbs=["A1", "A2"])],
    )  # one parcel, two AWBs
    # the same parcel stored twice without an id: same AWB and lines
    a, b = (
        parcel("", {1: 2}, "DELIVERED", awbs=["Z1"]),
        parcel("", {1: 2}, "DELIVERED", awbs=["Z1"]),
    )
    a["id"] = b["id"] = None
    await put(db_session, "R3", NOV5, [line(1, PN60, 2)], [a, b])
    rep = await report(db_session)
    assert product(rep, "Paan Flavour")[oc.DELIVERED] == 6  # 3 orders x 2, each once
    assert all(one(rep, n)["lines"][0]["delivered_packs"] == 2 for n in ("R1", "R2", "R3"))
    reasons = {x["reason"] for x in rep["exceptions"]["rows"] if x["order_number"] == "R2"}
    assert oc.R_SEVERAL_AWBS in reasons  # visible, and still counted once


async def test_a_cancelled_fulfilment_is_ignored_and_its_quantity_stays_open(db_session):
    await put(
        db_session,
        "F1",
        NOV5,
        [line(1, PN60, 2)],
        [parcel("c1", {1: 2}, "CANCELED", state="CANCELLED")],
    )
    rep = await report(db_session)
    assert one(rep, "F1")["status"] == oc.PENDING
    assert (
        product(rep, "Paan Flavour")[oc.PENDING] == 2
        and product(rep, "Paan Flavour")[oc.DELIVERED] == 0
    )


async def test_an_ambiguous_shared_awb_is_other_with_an_exception(db_session):
    await put(db_session, "A1", NOV5, [line(1, PN60, 1)], [parcel("a1", {1: 1}, awbs=["SAME"])])
    await put(db_session, "A2", NOV5, [line(1, PN60, 1)], [parcel("a2", {1: 1}, awbs=["SAME"])])
    rep = await report(db_session)
    assert rep["statuses"][oc.OTHER] == 2 and rep["statuses"][oc.DELIVERED] == 0
    assert {x["reason"] for x in rep["exceptions"]["rows"]} >= {oc.R_SHARED_AWB}


# ================================================================ 11: RTO is never delivered
async def test_rto_is_not_delivered_and_unconfirmed_rto_is_kept_apart(db_session):
    await put(
        db_session,
        "T1",
        NOV5,
        [line(1, PN60, 2)],
        [parcel("t1", {1: 2}, "NOT_DELIVERED", awbs=["R-A"])],
    )
    await ship(db_session, "R-A", "T1", "RTO DELIVERED")
    await put(
        db_session,
        "T2",
        NOV5,
        [line(1, PN60, 3)],
        [parcel("t2", {1: 3}, "NOT_DELIVERED", awbs=["R-B"])],
    )
    # no Shiprocket record for R-B: only Shopify says "not delivered"
    rep = await report(db_session)
    p = product(rep, "Paan Flavour")
    assert p[oc.RTO] == 2 and p[oc.DELIVERED] == 0
    assert p[oc.OTHER] == 3 and p["unconfirmed_rto"] == 3  # kept apart, never counted as RTO
    assert one(rep, "T1")["status"] == oc.RTO and one(rep, "T2")["status"] == oc.OTHER
    assert rep["status_sub"]["other"] == {"unconfirmed_rto": 1} and rep["status_sub"]["rto"] == {
        "rto_returned": 1
    }
    row = next(x for x in rep["exceptions"]["rows"] if x["order_number"] == "T2")
    assert row["reason"] == "RTO not confirmed by courier" and row["quantity"] == 3
    assert rep["statuses"][oc.DELIVERED] == 0


# ================================================================ 12: unknown SKUs and exceptions
async def test_unknown_missing_and_bundle_skus_are_exceptions_but_the_order_is_still_counted(
    db_session,
):
    await put(
        db_session,
        "U1",
        NOV5,
        [
            line(1, "NOPE-1", 2),
            line(2, "", 1, "Typed item"),
            line(3, "KIT-9", 1, "Wellness Kit"),
            line(4, PN60, 1),
        ],
        [parcel("u1", {1: 2, 2: 1, 3: 1, 4: 1})],
    )
    rep = await report(db_session)
    assert rep["orders_total"] == 1 and rep["statuses"][oc.DELIVERED] == 1
    assert (
        product(rep, "Paan Flavour")[oc.DELIVERED] == 1
    )  # only the verified SKU is in the products
    assert sum(v["ordered"] for v in rep["unit_totals"].values()) == 1
    reasons = Counter(x["reason"] for x in rep["exceptions"]["rows"])
    assert reasons["SKU has no verified IMS conversion"] == 1
    assert reasons["The Shopify item has no SKU"] == 1
    assert reasons["Bundle or kit: not an IMS product"] == 1
    assert rep["unmapped"]["SKU has no verified IMS conversion"] == 2


# ================================================================ cancellations
async def test_a_cancelled_order_with_a_delivered_parcel_keeps_it_delivered_and_is_flagged(
    db_session,
):
    await put(
        db_session,
        "X1",
        NOV5,
        [line(1, PN60, 3)],
        [parcel("x1", {1: 1}, "DELIVERED")],
        cancelled=ist(2026, 11, 20),
    )
    rep = await report(db_session)
    p = product(rep, "Paan Flavour")
    assert (p[oc.DELIVERED], p[oc.CANCELLED], p["ordered"]) == (
        1,
        2,
        3,
    )  # delivery evidence not overwritten
    # Nothing is outstanding (the rest was cancelled), so the order is Delivered, and flagged.
    assert one(rep, "X1")["status"] == oc.DELIVERED
    assert oc.R_CANCEL_DELIVERED in {x["reason"] for x in rep["exceptions"]["rows"]}


async def test_a_wholly_cancelled_order_is_cancelled_and_an_active_shipment_is_flagged(db_session):
    await put(db_session, "X2", NOV5, [line(1, PN60, 2)], cancelled=ist(2026, 11, 6))
    await put(
        db_session,
        "X3",
        NOV5,
        [line(1, PN60, 2)],
        [parcel("x3", {1: 2}, "IN_TRANSIT")],
        cancelled=ist(2026, 11, 6),
    )
    rep = await report(db_session)
    assert one(rep, "X2")["status"] == oc.CANCELLED
    assert one(rep, "X3")["status"] == oc.IN_TRANSIT
    assert oc.R_CANCEL_ACTIVE in {
        x["reason"] for x in rep["exceptions"]["rows"] if x["order_number"] == "X3"
    }
    assert product(rep, "Paan Flavour")[oc.CANCELLED] == 2


# ================================================================ pending / processing / conflicts
async def test_unfulfilled_quantity_is_pending_or_processing_by_shiprocket_evidence(db_session):
    await put(db_session, "Q1", NOV5, [line(1, PN60, 1)])  # nothing anywhere
    await put(db_session, "Q2", NOV5, [line(1, PN60, 2)])
    await ship(db_session, None, "Q2", "NEW")  # a shipment exists but has not been picked up
    await put(db_session, "Q3", NOV5, [line(1, PN60, 4)])
    await ship(
        db_session, "Q3A", "Q3", "DELIVERED"
    )  # Shiprocket shipped it, Shopify never fulfilled
    rep = await report(db_session)
    assert (one(rep, "Q1")["status"], one(rep, "Q2")["status"], one(rep, "Q3")["status"]) == (
        oc.PENDING,
        oc.PROCESSING,
        oc.OTHER,
    )
    assert oc.R_NO_FULFILMENT in {
        x["reason"] for x in rep["exceptions"]["rows"] if x["order_number"] == "Q3"
    }
    assert (
        one(rep, "Q2")["status_source"] == "Shiprocket"
        and one(rep, "Q1")["status_source"] == "Shopify"
    )


async def test_conflicting_statuses_are_other_and_never_silently_delivered(db_session):
    await put(
        db_session,
        "K1",
        NOV5,
        [line(1, PN60, 2)],
        [parcel("k1", {1: 2}, "DELIVERED", awbs=["K-A"])],
    )
    await ship(db_session, "K-A", "K1", "RTO DELIVERED")
    await put(
        db_session,
        "K2",
        NOV5,
        [line(1, PN60, 1)],
        [parcel("k2", {1: 1}, "FULFILLED", awbs=["K-B"])],
    )
    rep = await report(db_session)
    assert one(rep, "K1")["status"] == oc.OTHER and "conflict" in one(rep, "K1")["status_sub"]
    assert one(rep, "K2")["status"] == oc.OTHER  # fulfilled without a delivery status
    assert rep["statuses"][oc.DELIVERED] == 0
    assert {x["reason"] for x in rep["exceptions"]["rows"]} >= {oc.R_CONFLICT, oc.R_NO_STATUS}


async def test_delivery_attempted_is_in_transit_with_its_own_sub_status(db_session):
    await put(
        db_session, "G1", NOV5, [line(1, PN60, 2)], [parcel("g1", {1: 2}, "ATTEMPTED_DELIVERY")]
    )
    await put(db_session, "G2", NOV5, [line(1, PN60, 1)], [parcel("g2", {1: 1}, "IN_TRANSIT")])
    rep = await report(db_session)
    p = product(rep, "Paan Flavour")
    assert (p[oc.IN_TRANSIT], p["delivery_attempted"]) == (3, 2)
    assert rep["statuses"][oc.IN_TRANSIT] == 2 and rep["status_sub"][oc.ATTEMPTED] == 1
    assert (
        one(rep, "G1")["status"] == oc.IN_TRANSIT and oc.ATTEMPTED in one(rep, "G1")["status_sub"]
    )


@pytest.mark.parametrize(
    ("shopify", "shiprocket", "bucket", "sub", "reasons"),
    [
        ("DELIVERED", [], oc.DELIVERED, "", []),
        ("DELIVERED", ["DELIVERED"], oc.DELIVERED, "", []),
        ("DELIVERED", ["OUT FOR DELIVERY"], oc.DELIVERED, "", []),  # Shiprocket simply older
        ("DELIVERED", ["RTO DELIVERED"], oc.OTHER, "conflict", [oc.R_CONFLICT]),
        ("IN_TRANSIT", ["DELIVERED"], oc.DELIVERED, "", []),
        ("NOT_DELIVERED", ["RTO DELIVERED"], oc.RTO, "rto_returned", []),
        ("NOT_DELIVERED", ["REACHED BACK AT SELLER CITY"], oc.RTO, "rto_returned", []),
        ("NOT_DELIVERED", ["RTO IN TRANSIT"], oc.RTO, "rto_in_transit", []),
        ("NOT_DELIVERED", ["RTO INITIATED"], oc.RTO, "rto_initiated", []),
        ("NOT_DELIVERED", [], oc.OTHER, "unconfirmed_rto", [oc.R_UNCONFIRMED_RTO]),
        ("NOT_DELIVERED", ["SELF FULFILLED"], oc.OTHER, "unconfirmed_rto", [oc.R_UNCONFIRMED_RTO]),
        (
            "NOT_DELIVERED",
            ["UNDELIVERED-1ST ATTEMPT"],
            oc.IN_TRANSIT,
            oc.ATTEMPTED,
            [oc.R_CONFLICT],
        ),
        ("NOT_DELIVERED", ["OUT FOR DELIVERY"], oc.OFD, "", [oc.R_CONFLICT]),
        ("OUT_FOR_DELIVERY", [], oc.OFD, "", []),
        ("ATTEMPTED_DELIVERY", [], oc.IN_TRANSIT, oc.ATTEMPTED, []),
        ("ATTEMPTED_DELIVERY", ["OUT FOR DELIVERY"], oc.OFD, "", []),
        ("ATTEMPTED_DELIVERY", ["UNDELIVERED-2ND ATTEMPT"], oc.IN_TRANSIT, oc.ATTEMPTED, []),
        ("IN_TRANSIT", [], oc.IN_TRANSIT, "", []),
        ("IN_TRANSIT", ["PICKED UP"], oc.IN_TRANSIT, "", []),
        ("IN_TRANSIT", ["OUT FOR PICKUP"], oc.PROCESSING, "", []),
        ("CONFIRMED", [], oc.PROCESSING, "", []),
        ("LABEL_PRINTED", [], oc.PROCESSING, "", []),
        ("FULFILLED", [], oc.OTHER, "no_delivery_status", [oc.R_NO_STATUS]),
        ("FULFILLED", ["SELF FULFILLED"], oc.OTHER, "no_delivery_status", [oc.R_NO_STATUS]),
        ("FULFILLED", ["DELIVERED"], oc.DELIVERED, "", []),
        ("IN_TRANSIT", ["UNTRACEABLE"], oc.OTHER, "lost_or_damaged", [oc.R_LOST]),
        ("SOMETHING_NEW", [], oc.OTHER, "unrecognised_status", [oc.R_UNKNOWN_STATUS]),
    ],
)
def test_parcel_status_mapping(shopify, shiprocket, bucket, sub, reasons):
    got_bucket, got_sub, source, got_reasons = oc.classify_parcel(shopify, shiprocket)
    assert (got_bucket, got_sub) == (bucket, sub)
    assert [r for r, _ in got_reasons] == reasons
    assert source


def test_order_status_precedence():
    f = oc.order_status
    assert f(Counter({oc.DELIVERED: 5}), 5)[0] == oc.DELIVERED
    assert (
        f(Counter({oc.DELIVERED: 3, oc.CANCELLED: 2}), 5)[0] == oc.DELIVERED
    )  # the rest was cancelled
    assert f(Counter({oc.DELIVERED: 3, oc.IN_TRANSIT: 2}), 5)[0] == oc.PARTIAL
    assert f(Counter({oc.DELIVERED: 1, oc.RTO: 1}), 2)[0] == oc.PARTIAL  # RTO is not delivery
    assert f(Counter({oc.CANCELLED: 4}), 4)[0] == oc.CANCELLED
    assert f(Counter({oc.OFD: 1, oc.IN_TRANSIT: 1, oc.RTO: 1}), 3)[0] == oc.OFD
    assert f(Counter({oc.IN_TRANSIT: 1, oc.RTO: 1}), 2)[0] == oc.IN_TRANSIT
    assert f(Counter({oc.RTO: 2}), 2)[0] == oc.RTO
    assert f(Counter({oc.RTO: 1, oc.OTHER: 1}), 2)[0] == oc.RTO
    assert f(Counter({oc.OTHER: 1, oc.PROCESSING: 1}), 2)[0] == oc.OTHER
    assert f(Counter({oc.PROCESSING: 1, oc.PENDING: 1}), 2)[0] == oc.PROCESSING
    assert f(Counter({oc.PENDING: 3}), 3)[0] == oc.PENDING
    assert f(Counter(), 0)[0] == oc.OTHER


# ================================================================ 14-15: reconciliation
async def _mixed_month(db) -> None:
    await put(
        db,
        "Z1",
        ist(2026, 11, 1, 0, 0, 1),
        [line(1, PN120, 2), line(2, BV60, 1)],
        [parcel("z1", {1: 2, 2: 1})],
    )
    await put(db, "Z2", ist(2026, 11, 2), [line(1, BF90, 4)], [parcel("z2", {1: 4}, "IN_TRANSIT")])
    await put(
        db,
        "Z3",
        ist(2026, 11, 2, 18),
        [line(1, SG60, 3)],
        [parcel("z3", {1: 3}, "OUT_FOR_DELIVERY")],
    )
    await put(
        db,
        "Z4",
        ist(2026, 11, 9),
        [line(1, PN60, 5)],
        [parcel("z4", {1: 5}, "NOT_DELIVERED", awbs=["Z-R"])],
    )
    await ship(db, "Z-R", "Z4", "RTO INITIATED")
    await put(db, "Z5", ist(2026, 11, 15), [line(1, "ARJ-PLS-30", 2)], cancelled=ist(2026, 11, 16))
    await put(db, "Z6", ist(2026, 11, 30, 23, 59, 59), [line(1, PN180, 1), line(2, "BOGUS", 7)])
    await put(
        db,
        "Z7",
        ist(2026, 11, 30),
        [line(1, PN60, 2), line(2, BF90, 1)],
        [parcel("z7a", {1: 1}, "DELIVERED"), parcel("z7b", {1: 1, 2: 1}, "CONFIRMED")],
    )


async def test_every_identity_reconciles_on_a_mixed_month(db_session):
    await _mixed_month(db_session)
    rep = await report(db_session)
    total = rep["orders_total"]
    assert total == 7
    # order statuses add up to the cohort, daily rows add up to the cohort
    assert sum(rep["statuses"].values()) == total
    assert sum(d["orders"] for d in rep["daily"]) == total
    for s in oc.ORDER_STATUSES:
        assert sum(d[s] for d in rep["daily"]) == rep["statuses"][s]
    by_day = {d["date"]: d["orders"] for d in rep["daily"]}
    assert by_day["2026-11-01"] == 1 and by_day["2026-11-02"] == 2 and by_day["2026-11-30"] == 2
    # per SKU, per product, per unit: ordered == the buckets, exactly
    for c in rep["categories"]:
        for p in c["products"]:
            assert p["ordered"] == sum(p[b] for b in oc.BUCKETS), p["name"]
            assert p["ordered"] == sum(s["ordered"] for s in p["skus"])
            for s in p["skus"]:
                assert s["ordered"] == sum(s[b] for b in oc.BUCKETS), s["sku"]
                assert s["ordered"] == s["packs_ordered"] * s["units_per_pack"]
    for unit, v in rep["unit_totals"].items():
        assert v["ordered"] == sum(v[b] for b in oc.BUCKETS), unit
    # the individual order lines add up to the product totals, per unit and per bucket
    ordered, delivered = Counter(), Counter()
    for o in rep["orders"]["rows"]:
        for ln in o["lines"]:
            if ln["mapped"]:
                ordered[ln["unit"]] += ln["ordered_units"]
                delivered[ln["unit"]] += ln["delivered_units"]
                assert sum(ln["buckets"].values()) == ln["ordered_packs"]  # line-level identity
    for unit in ("Outer", "Bottle", "Jar"):
        assert ordered[unit] == rep["unit_totals"][unit]["ordered"]
        assert delivered[unit] == rep["unit_totals"][unit][oc.DELIVERED]
    assert (
        rep["unit_totals"]["Outer"]["ordered"] == 2 * 2 + 5 + 3 + 2
    )  # PN120x2, PN60x5, PN180x1, PN60x2
    # unknown SKU only in exceptions, the order still counted
    assert one(rep, "Z6")["status"] == oc.PENDING
    assert rep["unmapped"]["SKU has no verified IMS conversion"] == 7


async def test_selecting_a_date_filters_the_orders_by_placement_date_only(db_session):
    await _mixed_month(db_session)
    rep = await report(db_session, day=date(2026, 11, 2))
    assert [o["order_number"] for o in rep["orders"]["rows"]] == ["Z2", "Z3"]
    assert (
        rep["orders"]["total"] == 2 and rep["orders_total"] == 7
    )  # the cohort summary is unchanged


async def test_filters_search_by_order_product_sku_and_status(db_session):
    await _mixed_month(db_session)
    names = lambda r: sorted(o["order_number"] for o in r["orders"]["rows"])  # noqa: E731
    assert names(await report(db_session, q="z7")) == ["Z7"]
    assert names(await report(db_session, product="Brain Fuel Capsules")) == ["Z2", "Z7"]
    assert names(await report(db_session, sku="pn-60")) == ["Z4", "Z7"]
    assert names(await report(db_session, status=oc.RTO)) == ["Z4"]
    assert names(await report(db_session, status=oc.PARTIAL)) == ["Z7"]
    with pytest.raises(ValidationError):
        await oc.build(db_session, "2026-11", status="nope")


# ================================================================ 16: Excel matches the page
async def test_excel_has_six_sheets_and_matches_the_report(db_session):
    await _mixed_month(db_session)
    rep = await report(db_session)
    book = load_workbook(BytesIO(oc.to_xlsx(rep)))
    assert book.sheetnames == [
        "Monthly Summary",
        "Product-wise Quantities",
        "Daily Order Breakdown",
        "Individual Order Details",
        "SKU Breakdown",
        "Data Exceptions",
    ]
    summary = {r[0].value: r[1].value for r in book["Monthly Summary"].iter_rows(min_row=2)}
    assert summary["Total orders placed"] == rep["orders_total"]
    for s in oc.ORDER_STATUSES:
        assert summary[oc.LABELS[s]] == rep["statuses"][s]
    for unit in ("Outer", "Bottle", "Jar"):
        assert summary[f"Ordered quantity ({unit})"] == rep["unit_totals"][unit]["ordered"]

    prod = list(book["Product-wise Quantities"].iter_rows(min_row=2, values_only=True))
    assert len(prod) == 16
    for row in prod:
        p = product(rep, row[1])
        assert (row[2], row[3], row[4]) == (p["unit"], p["ordered"], p[oc.DELIVERED])
    totals = Counter()
    for row in prod:
        totals[row[2]] += row[3]
    assert dict(totals) == {u: rep["unit_totals"][u]["ordered"] for u in ("Outer", "Bottle", "Jar")}

    daily = list(book["Daily Order Breakdown"].iter_rows(min_row=2, values_only=True))
    assert sum(r[1] for r in daily) == rep["orders_total"] and len(daily) == 30
    lines = list(book["Individual Order Details"].iter_rows(min_row=2, values_only=True))
    assert len(lines) == sum(len(o["lines"]) for o in rep["orders"]["rows"])
    assert sum(r[6] or 0 for r in lines) == sum(v["ordered"] for v in rep["unit_totals"].values())
    sku_rows = list(book["SKU Breakdown"].iter_rows(min_row=2, values_only=True))
    assert sum(r[6] for r in sku_rows) == sum(v["ordered"] for v in rep["unit_totals"].values())
    exc = list(book["Data Exceptions"].iter_rows(min_row=2, values_only=True))
    assert len(exc) == rep["exceptions"]["total"] and exc


async def test_the_excel_order_and_exception_sheets_use_the_same_filters(db_session):
    await _mixed_month(db_session)
    rep = await report(db_session, status=oc.RTO, exception_q="Z4")
    book = load_workbook(BytesIO(oc.to_xlsx(rep)))
    assert {
        r[0] for r in book["Individual Order Details"].iter_rows(min_row=2, values_only=True)
    } == {"Z4"}
    assert all(r[0] == "Z4" for r in book["Data Exceptions"].iter_rows(min_row=2, values_only=True))
    assert book["Monthly Summary"]["B12"].value == 7  # the cohort summary is never filtered


# ================================================================ 17: read only
async def test_the_report_never_changes_inventory_or_writes_anything(db_session):
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100, other_stock=50)
    await _mixed_month(db_session)

    async def state():
        rows = (
            await db_session.execute(
                select(ImsLedger.id, ImsLedger.quantity_delta).order_by(ImsLedger.id)
            )
        ).all()
        bal = (
            await db_session.execute(
                select(ImsBalance.id, ImsBalance.quantity).order_by(ImsBalance.id)
            )
        ).all()
        return rows, bal

    before = await state()
    snapshots = await db_session.scalar(select(func.count()).select_from(CommerceOrderSnapshot))
    rep = await oc.build(db_session, "2026-11", full=True)
    oc.to_xlsx(rep)
    assert await state() == before and len(before[0]) == 2  # two stock-in rows, untouched
    assert (
        await db_session.scalar(select(func.count()).select_from(CommerceOrderSnapshot))
        == snapshots
    )
    assert not db_session.new and not db_session.dirty and not db_session.deleted


# ================================================================ pagination, freshness, API
async def test_the_order_table_pages_and_reports_the_filtered_total(db_session):
    for i in range(7):
        await put(db_session, f"PG{i}", ist(2026, 11, 3, 10 + i), [line(1, PN60, 1)])
    page = await oc.build(db_session, "2026-11", page=2, page_size=3)
    assert (
        page["orders"]["total"] == 7
        and len(page["orders"]["rows"]) == 3
        and page["orders"]["page"] == 2
    )
    assert [o["order_number"] for o in page["orders"]["rows"]] == ["PG3", "PG4", "PG5"]
    assert page["exceptions"]["total"] == 0


async def test_freshness_names_each_source_and_never_claims_live_data(db_session):
    await put(db_session, "FR1", NOV5, [line(1, PN60, 1)])
    await ship(db_session, "FR-A", "FR1", "NEW")
    rep = await report(db_session)
    r = rep["refresh"]
    assert set(r) >= {
        "shopify_orders",
        "shopify_products",
        "shiprocket_orders",
        "shiprocket_tracking",
        "coverage",
        "note",
    }
    assert r["shopify_orders"] and rep["generated_at"]
    assert "not live" in r["note"] and "last Shopify and Shiprocket fetch" in r["note"]
    assert rep["boundaries"]["start_utc"].startswith("2026-10-31T18:30")


async def test_the_cohort_is_selected_by_creation_time_not_by_delivery_or_update(db_session):
    await put(
        db_session,
        "OLD",
        ist(2026, 9, 28),
        [line(1, PN60, 1)],
        [parcel("o1", {1: 1}, delivered="2026-11-05T06:00:00Z")],
    )  # delivered in Nov
    await put(
        db_session,
        "NEW1",
        ist(2026, 11, 29),
        [line(1, PN60, 1)],
        [parcel("o2", {1: 1}, "IN_TRANSIT")],
    )
    rep = await report(db_session)
    assert [o["order_number"] for o in rep["orders"]["rows"]] == ["NEW1"]
    assert (await report(db_session, "2026-09"))["orders_total"] == 1


async def test_api_needs_ims_read_and_serves_the_report_and_its_export(
    db_session, client, make_authenticated_client
):
    await _mixed_month(db_session)
    url = "/api/v1/ims/delivery-report/order-cohort"
    for path in (url, url + "/export"):
        assert (await client.get(path, params={"month": "2026-11"})).status_code == 401
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="o@x.com"
    )
    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="r@x.com"
    )
    assert (await outsider.get(url, params={"month": "2026-11"})).status_code == 403

    r = await reader.get(url, params={"month": "2026-11", "status": "rto", "page_size": 5})
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["orders_total"] == 7 and data["orders"]["total"] == 1
    assert data["orders"]["rows"][0]["order_number"] == "Z4"
    assert len(data["categories"]) == 3 and "_cohort" not in data
    assert (await reader.get(url, params={"month": "2026-13"})).status_code == 422
    assert (
        await reader.get(url, params={"month": "2026-11", "status": "bogus"})
    ).status_code == 422
    assert (await reader.get(url, params={"month": "2026-11", "date": "2026-11-02"})).json()[
        "data"
    ]["orders"]["total"] == 2

    ex = await reader.get(url + "/export", params={"month": "2026-11"})
    assert (
        ex.status_code == 200 and "order-cohort_2026-11.xlsx" in ex.headers["content-disposition"]
    )
    assert len(load_workbook(BytesIO(ex.content)).sheetnames) == 6


# ================================================================ months list and cache
async def test_available_months_lists_ist_months_with_orders_newest_first(db_session):
    await put(db_session, "M-OCT", datetime(2026, 10, 31, 18, 29, tzinfo=UTC), [line(1, PN60, 1)])
    await put(db_session, "M-NOV1", datetime(2026, 10, 31, 18, 30, tzinfo=UTC), [line(1, PN60, 1)])
    await put(db_session, "M-NOV2", NOV5, [line(1, PN60, 1)])
    await put(db_session, "M-JAN", ist(2027, 1, 1, 0, 0, 1), [line(1, PN60, 1)])
    months = await oc.available_months(db_session)
    assert [(m["month"], m["orders"]) for m in months] == [
        ("2027-01", 1),
        ("2026-11", 2),
        ("2026-10", 1),
    ]
    assert months[0]["label"] == "January 2027"


async def test_the_months_endpoint_needs_ims_read(db_session, client, make_authenticated_client):
    url = "/api/v1/ims/delivery-report/order-cohort/months"
    await put(db_session, "M1", NOV5, [line(1, PN60, 1)])
    assert (await client.get(url)).status_code == 401
    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="m@x.com"
    )
    r = await reader.get(url)
    assert r.status_code == 200 and r.json()["data"]["months"] == [
        {"month": "2026-11", "label": "November 2026", "orders": 1}
    ]


async def test_the_cache_serves_repeat_reads_but_a_fetch_shows_up_at_once(db_session):
    await put(db_session, "CA1", NOV5, [line(1, PN60, 1)], [parcel("c1", {1: 1})])
    first = await oc.build(db_session, "2026-11")
    assert first["orders_total"] == 1 and oc._CACHE  # noqa: SLF001
    again = await oc.build(db_session, "2026-11", q="CA1")  # a filter reuses the computed month
    assert again["orders_total"] == 1 and again["orders"]["total"] == 1
    await put(db_session, "CA2", NOV5, [line(1, PN60, 2)])  # new stored data changes the version
    changed = await oc.build(db_session, "2026-11")
    assert changed["orders_total"] == 2 and changed["statuses"][oc.PENDING] == 1
    await ship(db_session, None, "CA2", "NEW")  # new Shiprocket evidence too
    assert (await oc.build(db_session, "2026-11"))["statuses"][oc.PROCESSING] == 1


async def test_last_status_update_is_the_delivery_time_or_the_latest_status_check(db_session):
    await put(
        db_session,
        "LU1",
        NOV5,
        [line(1, PN60, 1)],
        [parcel("l1", {1: 1}, delivered="2026-11-09T06:30:00Z")],
    )
    await put(
        db_session,
        "LU2",
        NOV5,
        [line(1, PN60, 1)],
        [parcel("l2", {1: 1}, "IN_TRANSIT", awbs=["LU-A"])],
    )
    checked = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    await ship(db_session, "LU-A", "LU2", "IN TRANSIT", checked=checked)
    rep = await report(db_session)
    # delivered: when it was delivered (12:00 IST on 9 Nov), not when anything was fetched
    assert one(rep, "LU1")["last_update"] == "2026-11-09T12:00:00+05:30"
    # in transit: the latest time Shiprocket's tracking was checked (13:30 IST on 20 Nov)
    assert one(rep, "LU2")["last_update"] == "2026-11-20T13:30:00+05:30"


async def test_a_returned_parcel_shows_when_the_courier_says_it_came_back(db_session):
    await put(
        db_session,
        "LU3",
        NOV5,
        [line(1, PN60, 1)],
        [parcel("l3", {1: 1}, "NOT_DELIVERED", awbs=["LU-R"])],
    )
    await ship(
        db_session,
        "LU-R",
        "LU3",
        "RTO DELIVERED",
        rto_delivered=datetime(2026, 11, 18, 4, 30, tzinfo=UTC),
    )
    rep = await report(db_session)
    assert one(rep, "LU3")["status"] == oc.RTO
    assert one(rep, "LU3")["last_update"] == "2026-11-18T10:00:00+05:30"
