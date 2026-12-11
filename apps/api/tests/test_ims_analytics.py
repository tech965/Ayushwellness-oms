"""IMS dashboard analytics: units are never mixed, unknown is not zero, and
totals reconcile with Inventory History."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from app.core.exceptions import ValidationError
from app.core.timezone import ist_today
from app.models.ims import ImsItem, ImsLedger
from app.services.ims_analytics_service import ImsAnalyticsService, periods
from app.services.ims_service import IMSService
from app.services.ims_shipment_stock_service import ShipmentStockService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.ims_shipment_stock_helpers import World, activate, hold_automatic_rto

pytestmark = pytest.mark.asyncio

URL = "/api/v1/ims/analytics"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    """Bottles (approved), jars (approved), one unapproved product, one box."""
    w = await World(db_session).setup()
    await w.item("BOTTLE-1", stock=100, other_stock=40)
    await w.item("BOTTLE-2", stock=5)
    await w.item("JAR-1", stock=70)
    await w.item("MYSTERY", stock=999)
    await w.approve("BOTTLE-1", ("BOTTLE-1", 1), unit="Bottle")
    await w.approve("BOTTLE-2", ("BOTTLE-2", 1), unit="Bottle")
    await w.approve("JAR-1", ("JAR-1", 1), unit="Jar")
    return w


async def _run(db: AsyncSession, **kwargs):
    kwargs.setdefault("unit", "finished:bottle")
    return await ImsAnalyticsService(db).analytics(**kwargs)


async def _adjust(w: World, sku: str, kind: str, quantity: int, direction=None, warehouse=None):
    data = {
        "idempotency_key": uuid.uuid4().hex, "warehouse_id": warehouse or w.w402,
        "item_id": w.items[sku], "quantity": quantity, "adjustment_type": kind,
    }
    if direction:
        data["direction"] = direction
    await IMSService(w.db, await w.user()).adjust(data)


async def _transfer(w: World, sku: str, quantity: int):
    await IMSService(w.db, await w.user()).transfer({
        "idempotency_key": uuid.uuid4().hex, "source_warehouse_id": w.w402,
        "destination_warehouse_id": w.w251,
        "lines": [{"item_id": w.items[sku], "quantity": quantity}],
    })


async def _history(w: World, sku: str, days_ago: int, delta: int, kind: str = "inward"):
    """A back-dated ledger row (the services always stamp 'now')."""
    before = await w.db.scalar(
        select(func.coalesce(func.sum(ImsLedger.quantity_delta), 0)).where(
            ImsLedger.item_id == w.items[sku], ImsLedger.warehouse_id == w.w402))
    w.db.add(ImsLedger(
        movement_type=kind, warehouse_id=w.w402, item_id=w.items[sku], quantity_delta=delta,
        quantity_before=max(before, 0), quantity_after=max(before, 0) + delta,
        occurred_at=datetime.now(UTC) - timedelta(days=days_ago),
    ))
    await w.db.commit()


def _by_key(rows):
    return {r["key"]: r for r in rows}


# ----------------------------------------------------------------- units
async def test_units_are_separate_and_unapproved_products_stand_alone(world: World):
    data = await _run(world.db)
    approved = [u for u in data["units"] if u["approved"]]
    assert [(u["key"], u["products"], u["quantity"]) for u in approved] == [
        ("finished:bottle", 2, 145), ("finished:jar", 1, 70)]
    # The unapproved product is its own unit, listed after the approved ones.
    alone = [u for u in data["units"] if not u["approved"]]
    assert [(u["products"], u["quantity"]) for u in alone] == [(1, 999)]
    assert data["units"][-1] is alone[0]
    assert data["unapproved"]["products"] == 1
    assert data["balance"]["totals"]["closing"] == 145  # no jars, no 999 unapproved
    jars = await _run(world.db, unit="finished:jar")
    assert jars["balance"]["totals"]["closing"] == 70
    assert all("999" not in str(r["quantity"]) for r in jars["top_stock"]["rows"])
    mystery = await _run(world.db, unit=alone[0]["key"])
    assert mystery["balance"]["totals"]["closing"] == 999
    assert [r["quantity"] for r in mystery["top_stock"]["rows"]] == [999]


async def test_without_any_approved_unit_each_product_is_charted_alone(db_session):
    w = await World(db_session).setup()
    await w.item("MYSTERY", stock=12)
    await w.item("OTHER", stock=7)
    data = await ImsAnalyticsService(db_session).analytics()
    assert [u["approved"] for u in data["units"]] == [False, False]
    assert sorted(u["quantity"] for u in data["units"]) == [7, 12]  # never added: not 19
    chosen = data["filters"]["unit"]
    assert chosen == data["units"][0]["key"]
    for section in ("balance", "warehouses", "top_stock"):
        assert data[section]["available"] is True, section
    assert data["balance"]["totals"]["closing"] == data["units"][0]["quantity"]
    assert data["health"]["healthy"] + data["health"]["low_stock"] == 2  # counted, not summed


async def test_two_different_units_for_one_product_are_not_trusted(world: World):
    from app.models.ims_shipment_stock import ImsSkuUnitRule

    world.db.add(ImsSkuUnitRule(
        sku="OTHER", ims_item_id=world.items["JAR-1"], count_unit="Box", units_per_sale=1,
        approved_by=world.user_id, approved_at=datetime.now(UTC)))
    await world.db.commit()
    data = await _run(world.db)
    assert [u["key"] for u in data["units"] if u["approved"]] == ["finished:bottle"]
    assert data["unapproved"]["products"] == 2  # each is charted alone, never as a Jar or Box


# -------------------------------------------------------- reconciliation
async def test_balance_reconciles_with_inventory_history(world: World):
    await _history(world, "BOTTLE-1", 3, 20)
    await _adjust(world, "BOTTLE-1", "decrease", 4)
    await _adjust(world, "BOTTLE-1", "increase", 2)
    await _adjust(world, "BOTTLE-1", "damaged", 3)
    await _adjust(world, "BOTTLE-1", "count_correction", 1, direction="out")
    await _transfer(world, "BOTTLE-1", 10)
    today = ist_today()
    start = today - timedelta(days=6)

    for warehouse in (None, world.w402, world.w251):
        data = await _run(world.db, date_from=start, date_to=today, warehouse_id=warehouse)
        totals, balance = data["balance"]["totals"], data["balance"]
        # History's per-product figures, restricted to the unit's products.
        items = await IMSService(world.db).item_date_summary(
            date_from=start, date_to=today, warehouse_id=warehouse, page_size=200)
        bottles = [r for r in items["items"] if r["item"]["sku"] in ("BOTTLE-1", "BOTTLE-2")]
        assert balance["history"]["inward"] == sum(r["inward"] for r in bottles)
        assert balance["history"]["outward"] == sum(r["outward"] for r in bottles)
        assert totals["closing"] == sum(r["closing"] for r in bottles)
        previous = None
        for p in balance["periods"]:
            if not p["has_data"]:
                assert p["closing"] is None and p["inward"] is None
                continue
            flows = (p["inward"] - (p["outward"] or 0) + p["adjustments_in"]
                     - p["adjustments_out"] + p["transfers_in"] - p["transfers_out"]
                     + p["opening_loaded"])
            assert p["closing"] == (p["opening"] or 0) + flows
            if previous is not None:
                assert p["opening"] == previous  # consistent boundaries
            previous = p["closing"]
        assert previous == totals["closing"]


async def test_movement_buckets_keep_adjustments_and_transfers_apart(world: World):
    await _adjust(world, "BOTTLE-1", "decrease", 4)
    await _adjust(world, "BOTTLE-1", "increase", 2)
    await _adjust(world, "BOTTLE-1", "damaged", 3)
    await _adjust(world, "BOTTLE-1", "missing", 1)
    await _adjust(world, "BOTTLE-1", "count_correction", 5, direction="in")
    await _transfer(world, "BOTTLE-1", 10)
    data = await _run(world.db)
    totals = data["balance"]["totals"]
    assert (totals["inward"], totals["adjustments_in"], totals["adjustments_out"]) == (145, 7, 8)
    assert (totals["transfers_in"], totals["transfers_out"]) == (10, 10)
    assert totals["outward"] is None  # no dispatch records: unknown, not zero
    rows = _by_key(data["adjustments"]["rows"])
    manual = rows["manual"]
    assert (manual["added"], manual["removed"], manual["entries"]) == (2, 4, 2)
    assert (rows["corrections"]["added"], rows["corrections"]["removed"]) == (5, 0)
    assert (rows["discrepancies"]["added"], rows["discrepancies"]["removed"]) == (0, 4)
    assert rows["automated"]["added"] is None and "not recorded" in rows["automated"]["reason"]
    assert data["fastest_moving"]["available"] is False


async def test_periods_before_the_first_record_have_no_values(world: World):
    today = ist_today()
    data = await _run(world.db, date_from=today - timedelta(days=3), date_to=today)
    *earlier, last = data["balance"]["periods"]
    assert [p["has_data"] for p in earlier] == [False] * 3
    assert all(p["closing"] is None for p in earlier)
    assert last["has_data"] and last["opening"] is None and last["closing"] == 145
    assert data["balance"]["totals"]["opening"] is None
    past = await _run(world.db, date_from=today - timedelta(days=40),
                      date_to=today - timedelta(days=30))
    assert past["balance"]["available"] is False and past["balance"]["totals"] is None
    assert past["warehouses"]["available"] is False


async def test_period_boundaries_for_day_week_and_month():
    assert periods(date(2026, 11, 28), date(2026, 12, 1), "day")[-1] == (
        date(2026, 12, 1), date(2026, 12, 1))
    weeks = periods(date(2026, 11, 4), date(2026, 11, 18), "week")  # Wed .. Wed
    assert weeks == [(date(2026, 11, 4), date(2026, 11, 8)),
                     (date(2026, 11, 9), date(2026, 11, 15)),
                     (date(2026, 11, 16), date(2026, 11, 18))]
    months = periods(date(2026, 1, 20), date(2026, 3, 5), "month")
    assert months == [(date(2026, 1, 20), date(2026, 1, 31)),
                      (date(2026, 2, 1), date(2026, 2, 28)),
                      (date(2026, 3, 1), date(2026, 3, 5))]


async def test_ist_day_boundary(world: World):
    today = ist_today()
    midnight_ist = datetime(today.year, today.month, today.day, tzinfo=UTC) - timedelta(
        hours=5, minutes=30)
    world.db.add(ImsLedger(
        movement_type="inward", warehouse_id=world.w402, item_id=world.items["BOTTLE-2"],
        quantity_delta=7, quantity_before=0, quantity_after=7,
        occurred_at=midnight_ist - timedelta(minutes=1)))
    await world.db.commit()
    data = await _run(world.db, date_from=today, date_to=today)
    assert data["balance"]["totals"]["opening"] == 7  # 23:59 IST yesterday
    assert data["balance"]["totals"]["inward"] == 145


@pytest.mark.parametrize(
    "kwargs",
    [
        {"granularity": "year"},
        {"date_from": date(2026, 2, 2), "date_to": date(2026, 2, 1)},
        {"date_from": date(2025, 1, 1), "date_to": date(2026, 1, 1)},
    ],
)
async def test_invalid_ranges_are_rejected(world: World, kwargs):
    with pytest.raises(ValidationError):
        await _run(world.db, **kwargs)


# --------------------------------------------- warehouses, health, ranking
async def test_warehouse_comparison_marks_402_and_leaves_unrecorded_blank(world: World):
    from app.models.inventory_architecture import Warehouse

    world.db.add(Warehouse(code="310", name="Empty", is_ims=True))
    await world.db.commit()
    data = await _run(world.db, warehouse_id=world.w251)
    rows = {r["code"]: r for r in data["warehouses"]["rows"]}
    assert (rows["402"]["quantity"], rows["251"]["quantity"], rows["310"]["quantity"]) == (
        105, 40, None)
    assert rows["402"]["highlight"] and not rows["251"]["highlight"]
    assert rows["251"]["selected"] is True and rows["402"]["selected"] is False
    assert data["balance"]["totals"]["closing"] == 40  # same filter everywhere
    assert data["top_stock"]["rows"][0]["quantity"] == 40


async def test_health_counts_products_and_does_not_call_unrecorded_ones_out(world: World):
    await world.item("NEVER")  # registered, no stock history at all
    await _adjust(world, "BOTTLE-2", "decrease", 5)  # now genuinely out
    await world.item("LOW", stock=3)
    health = (await _run(world.db))["health"]
    assert (health["healthy"], health["low_stock"], health["out_of_stock"]) == (3, 1, 1)
    assert health["no_history"] == 1


async def test_top_stock_is_ranked_within_the_unit(world: World):
    rows = (await _run(world.db))["top_stock"]["rows"]
    assert [r["quantity"] for r in rows] == [140, 5]


async def test_filters_apply_to_every_quantity_section(world: World):
    data = await _run(world.db, q="BOTTLE-2")
    assert data["balance"]["totals"]["closing"] == 5
    assert sum(r["quantity"] or 0 for r in data["warehouses"]["rows"]) == 5
    assert [r["quantity"] for r in data["top_stock"]["rows"]] == [5]
    assert data["rto"]["initiated"]["value"] is None  # cannot filter parcels by product
    assert "category or product filter" in data["rto"]["initiated"]["reason"]


# ------------------------------------------------------ dispatch and RTO
async def test_rto_and_dispatch_metrics_are_unavailable_while_untracked(world: World):
    rto = (await _run(world.db))["rto"]
    for key in ("initiated", "delivered", "awaiting_oms", "awaiting_ims",
                "sellable_restored", "damaged_received"):
        assert rto[key]["value"] is None and rto[key]["reason"], key


async def test_rto_other_warehouse_is_not_applicable(world: World):
    rto = (await _run(world.db, warehouse_id=world.w251))["rto"]
    assert all(m["value"] is None and "402 only" in m["reason"] for m in rto.values())


async def test_automated_movements_returns_and_fastest_moving(world: World, monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)
    first, awb1 = await world.parcel("BOTTLE-1", 9)
    second, awb2 = await world.parcel("BOTTLE-2", 2)
    await world.travel(awb1, "PICKED UP", "OUT FOR DELIVERY", "RTO INITIATED", "RTO IN TRANSIT",
                       "RTO DELIVERED")
    await world.travel(awb2, "PICKED UP", "OUT FOR DELIVERY")

    data = await _run(world.db)
    rto = data["rto"]
    assert (rto["initiated"]["value"], rto["delivered"]["value"]) == (1, 1)
    assert rto["awaiting_ims"]["value"] == 1 and rto["awaiting_oms"]["value"] == 1
    assert (rto["sellable_restored"]["value"], rto["damaged_received"]["value"]) == (0, 0)

    [movement] = await world.movements(first)
    await ShipmentStockService(world.db, await world.user()).confirm_return(
        first, [{"movement_id": movement.id, "sellable_quantity": 6, "damaged_quantity": 2}])
    data = await _run(world.db)
    assert data["rto"]["sellable_restored"]["value"] == 6
    assert data["rto"]["damaged_received"]["value"] == 2
    assert data["rto"]["awaiting_ims"]["value"] == 0
    totals = data["balance"]["totals"]
    assert totals["outward"] == 11 and totals["closing"] == 145 - 11 + 6
    automated = _by_key(data["adjustments"]["rows"])["automated"]
    assert (automated["added"], automated["removed"], automated["entries"]) == (6, 11, 3)
    assert [r["quantity"] for r in data["fastest_moving"]["rows"]] == [9, 2]
    jars = await _run(world.db, unit="finished:jar")
    assert jars["rto"]["sellable_restored"]["value"] == 0


# ------------------------------------------------------------------- API
async def test_api_requires_ims_read_and_writes_nothing(
    db_session, client, make_authenticated_client, world: World
):
    assert (await client.get(URL)).status_code == 401
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="o@x.com")
    assert (await outsider.get(URL)).status_code == 403
    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="r@x.com")

    async def counts():
        return [await db_session.scalar(select(func.count()).select_from(m))
                for m in (ImsLedger, ImsItem)]

    before = await counts()
    response = await reader.get(f"{URL}?granularity=week&unit=finished:jar")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["filters"]["unit"] == "finished:jar"
    assert (await reader.get(f"{URL}?granularity=hour")).status_code == 422
    assert await counts() == before


async def test_category_stock_stays_inside_one_unit(world: World):
    bottles = await _run(world.db)
    rows = bottles["category_stock"]["rows"]
    assert bottles["category_stock"]["available"] is True
    assert sum(r["quantity"] for r in rows) == 145  # bottles only: no jars, no 999
    jars = await _run(world.db, unit="finished:jar")
    assert sum(r["quantity"] for r in jars["category_stock"]["rows"]) == 70


async def test_empty_inventory_gives_a_plain_reason_not_an_approval_demand(db_session):
    await World(db_session).setup()  # warehouses only: no items, no ledger
    data = await ImsAnalyticsService(db_session).analytics()
    assert data["units"] == [] and data["filters"]["unit"] is None
    for section in ("balance", "warehouses", "top_stock", "category_stock", "adjustments"):
        assert data[section]["available"] is False, section
        assert "approv" not in (data[section]["reason"] or "").lower(), section
    assert data["health"]["healthy"] == data["health"]["low_stock"] == 0


async def test_item_with_no_ledger_rows_is_empty_history_not_zero_stock(db_session):
    w = await World(db_session).setup()
    await w.item("NEVER-STOCKED")  # an item, but nothing recorded
    data = await ImsAnalyticsService(db_session).analytics()
    assert data["balance"]["available"] is False
    assert "No stock has been recorded" in data["balance"]["reason"]
    assert data["balance"]["totals"] is None  # not a made-up zero
    assert data["health"]["no_history"] == 1


async def test_mixed_units_across_warehouses_stay_separate(world: World):
    bottles = await _run(world.db)
    rows = {r["code"]: r["quantity"] for r in bottles["warehouses"]["rows"]}
    assert rows == {"402": 105, "251": 40}  # bottles only, per warehouse
    mystery = await _run(world.db, unit=next(
        u["key"] for u in bottles["units"] if not u["approved"]))
    rows = {r["code"]: r["quantity"] for r in mystery["warehouses"]["rows"]}
    assert rows == {"402": 999, "251": None}  # never recorded there: no record, not 0
    assert mystery["warehouses"]["available"] is True
    only_251 = await _run(world.db, warehouse_id=world.w251)
    assert only_251["balance"]["totals"]["closing"] == 40


async def test_default_unit_is_the_unapproved_product_that_has_stock(db_session):
    w = await World(db_session).setup()
    await w.item("AAA-EMPTY")  # sorts first by name, holds nothing
    await w.item("ZZZ-STOCKED", stock=25)
    data = await ImsAnalyticsService(db_session).analytics()
    assert data["units"][0]["quantity"] == 25
    assert data["filters"]["unit"] == data["units"][0]["key"]
    assert data["balance"]["totals"]["closing"] == 25
