"""Today's courier shipments: every AWB with a Picked Up or RTO Delivered
scan on one IST day, one row per AWB, beside the stock that really moved."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from app.models.enums import IntegrationType, WebhookEventStatus
from app.models.integration import Integration, WebhookEvent
from app.models.shipment import ShipmentEvent
from app.services import courier_day_service as svc
from app.services.courier_recovery_service import UNMATCHED
from app.services.ims_shipment_stock_service import ShipmentStockService
from sqlalchemy.ext.asyncio import AsyncSession

from tests.ims_shipment_stock_helpers import START, World, activate, hold_automatic_rto

pytestmark = pytest.mark.asyncio

URL = "/api/v1/ims/shipment-stock"
DAY = date(2026, 12, 10)
# 00:00 IST on DAY is 18:30 UTC the day before.
DAY_START_UTC = datetime(2026, 12, 9, 18, 30, tzinfo=UTC)


def at(hours: float) -> datetime:
    """`hours` after 00:00 IST on DAY, as a UTC instant."""
    return DAY_START_UTC + timedelta(hours=hours)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100)
    return w


async def _scan(
    w: World, shipment_id, status: str, when: datetime, source="shiprocket_webhook", raw=None
) -> None:
    w.db.add(
        ShipmentEvent(
            shipment_id=shipment_id,
            status=status,
            source=source,
            event_timestamp=when,
            raw_payload=raw,
        )
    )
    await w.db.commit()


async def _rows(w: World, **kw) -> dict:
    return await svc.day_shipments(w.db, DAY, page_size=kw.pop("page_size", 50), **kw)


async def test_the_ist_day_includes_both_edges_and_nothing_outside(world: World):
    inside_first, _ = await world.parcel(confirm=False)
    inside_last, _ = await world.parcel(confirm=False)
    before, _ = await world.parcel(confirm=False)
    after, _ = await world.parcel(confirm=False)
    await _scan(world, inside_first, "PICKED UP", at(0))  # 00:00:00 IST
    await _scan(world, inside_last, "PICKED UP", at(24) - timedelta(seconds=1))  # 23:59:59
    await _scan(world, before, "PICKED UP", at(0) - timedelta(seconds=1))  # previous day
    await _scan(world, after, "PICKED UP", at(24))  # next day

    data = await _rows(world)

    assert {r["shipment_id"] for r in data["items"]} == {str(inside_first), str(inside_last)}
    assert data["total_items"] == 2


async def test_one_row_per_awb_with_the_first_pickup_and_both_times(world: World):
    shipment_id, awb = await world.parcel(confirm=False)
    for hours in (9, 9, 10):  # repeated pickup scans
        await _scan(world, shipment_id, "PICKED UP", at(hours))
    await _scan(world, shipment_id, "IN TRANSIT", at(11))  # not a relevant status
    await _scan(world, shipment_id, "RTO DELIVERED", at(15))

    [row] = (await _rows(world))["items"]

    assert row["awb"] == awb
    assert row["latest_status"] == "rto_delivered"
    assert row["picked_up_at"] == at(9).isoformat()  # the first pickup scan, not a repeat
    assert row["rto_delivered_at"] == at(15).isoformat()
    assert row["event_at"] == at(15).isoformat()
    assert row["courier"] == "Shiprocket"
    # The status filters see it under both views, still once each.
    assert (await _rows(world, status="picked_up"))["total_items"] == 1
    assert (await _rows(world, status="rto_delivered"))["total_items"] == 1


async def test_a_later_hub_scan_never_becomes_the_pickup_time_or_moves_the_day(world: World):
    """Shiprocket reports SHIPPED (a hub inscan, here after midnight) as Picked
    Up again. The pickup is the first scan: the parcel stays on its own day and
    keeps that time."""
    shipment_id, _ = await world.parcel(confirm=False)
    await _scan(world, shipment_id, "PICKED UP", at(14.9))  # 14:54 IST on DAY
    await _scan(world, shipment_id, "SHIPPED", at(24.9))  # 00:54 IST the next day

    [row] = (await _rows(world))["items"]
    assert row["picked_up_at"] == at(14.9).isoformat()
    next_day = await svc.day_shipments(world.db, DAY + timedelta(days=1), page_size=50)
    assert next_day["items"] == [] and next_day["total_items"] == 0
    assert (await svc.day_summary(world.db, DAY))["picked_up_shipments"] == 1
    assert (await svc.day_summary(world.db, DAY + timedelta(days=1)))["picked_up_shipments"] == 0


async def test_a_shipped_only_parcel_takes_the_pickup_time_from_its_own_scan_list(world: World):
    """Only a SHIPPED update (hub inscan at 00:54 the next day) was stored, but
    its payload lists the carrier's PICKED UP scan at 14:52: that is the pickup."""
    shipment_id, _ = await world.parcel(confirm=False)
    payload = {
        "scans": [
            {"date": "2026-12-10 14:52:00", "sr-status-label": "PICKED UP"},
            {"date": "2026-12-11 00:52:00", "sr-status-label": "SHIPPED"},
        ]
    }
    await _scan(world, shipment_id, "SHIPPED", at(24.9), raw=payload)

    [row] = (await _rows(world))["items"]  # listed on the day it was picked up
    assert row["picked_up_at"] == (at(14) + timedelta(minutes=52)).isoformat()
    next_day = await svc.day_shipments(world.db, DAY + timedelta(days=1), page_size=50)
    assert next_day["items"] == []


async def test_separate_awbs_of_one_order_stay_separate_rows(world: World):
    order_id, _ = await world.order(("SKU-A", 4))
    first, awb1 = await world.shipment(order_id)
    second, awb2 = await world.shipment(order_id)
    await _scan(world, first, "PICKED UP", at(9))
    await _scan(world, second, "PICKED UP", at(10))

    rows = (await _rows(world))["items"]

    assert sorted(r["awb"] for r in rows) == sorted([awb1, awb2])
    assert all("multi_parcel_order" in r["issues"] and r["parcels_for_order"] == 2 for r in rows)


async def test_a_shipment_without_movements_or_mapping_is_shown_and_labelled(world: World):
    order_id, _ = await world.order(("NO-RULE-SKU", 2), ("", 1))
    shipment_id, _ = await world.shipment(order_id)
    await _scan(world, shipment_id, "RTO DELIVERED", at(12))

    [row] = (await _rows(world))["items"]

    assert row["stock_status"] == "no_movement"
    assert row["deducted"] == [] and row["added"] == []
    assert row["unmapped_skus"] == ["NO-RULE-SKU"]
    assert {"sku_not_mapped", "empty_sku"} <= set(row["issues"])
    assert [(line["sku"], line["ordered_quantity"]) for line in row["lines"]] == [
        ("NO-RULE-SKU", 2),
        (None, 1),
    ]


async def test_stock_columns_come_only_from_real_movements(world: World, monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)
    await world.approve("SKU-A", ("SKU-A", 3))
    deducted_id, awb = await world.parcel("SKU-A", 2)  # 6 units once deducted
    await world.travel(awb, "PICKED UP", "OUT FOR DELIVERY")  # really deducts (test clock)
    # A repeated pickup scan never deducts again, and an RTO Delivered scan is not an
    # addition until the receipt is confirmed. The parcel sits on the day of its
    # first (real) pickup scan.
    await world.webhook(awb, "PICKED UP", 25)
    pickup_day = (START + timedelta(hours=24, minutes=330)).date()
    await world.webhook(awb, "RTO DELIVERED", 90)  # the stock rules see the return

    [row] = (await svc.day_shipments(world.db, pickup_day, page_size=50))["items"]
    assert row["stock_status"] == "rto_awaiting_receipt"
    assert [(d["sku"], d["quantity"]) for d in row["deducted"]] == [("SKU-A", 6)]
    assert row["added"] == []

    [move] = await world.movements(deducted_id)
    await ShipmentStockService(world.db, await world.user()).confirm_return(
        deducted_id, [{"movement_id": move.id, "sellable_quantity": 5, "damaged_quantity": 1}], None
    )
    [row] = (await svc.day_shipments(world.db, pickup_day, page_size=50))["items"]
    assert row["stock_status"] == "rto_added"
    assert [(a["sku"], a["quantity"]) for a in row["added"]] == [("SKU-A", 5)]
    assert await world.balance("SKU-A") == 100 - 6 + 5  # reading changed nothing


async def test_warehouse_stock_shows_balances_and_the_days_real_movements(
    world: World, monkeypatch, make_authenticated_client, db_session
):
    from app.core.timezone import ist_today

    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)
    await world.approve("SKU-A", ("SKU-A", 3))
    shipment_id, awb = await world.parcel("SKU-A", 2)
    await world.travel(awb, "PICKED UP", "OUT FOR DELIVERY")
    await world.webhook(awb, "RTO DELIVERED", 90)
    [move] = await world.movements(shipment_id)
    await ShipmentStockService(world.db, await world.user()).confirm_return(
        shipment_id, [{"movement_id": move.id, "sellable_quantity": 4, "damaged_quantity": 2}], None
    )
    await world.item("AW-SG-GM-30", stock=12)
    await world.item("GTDT-BDL1", stock=45)  # a bundle: shown, not in the Outers total

    ledger_day = (await svc.warehouse_stock(world.db, ist_today()))["items"]
    rows = {r["sku"]: r for r in ledger_day}
    assert (rows["SKU-A"]["balance"], rows["SKU-A"]["deducted"], rows["SKU-A"]["added"]) == (
        98,
        6,
        4,
    )
    assert (rows["AW-SG-GM-30"]["product"], rows["AW-SG-GM-30"]["unit"]) == (
        "Sleep Gummies (30)",
        "Outer",
    )
    assert rows["GTDT-BDL1"]["in_sku_table"] is False
    data = await svc.warehouse_stock(world.db, ist_today())
    assert data["totals"]["balance"] == 12  # only verified-table products
    assert (data["totals"]["deducted"], data["totals"]["added"]) == (6, 4)
    # Another day shows the balance but none of today's movements.
    other = {r["sku"]: r for r in (await svc.warehouse_stock(world.db, DAY))["items"]}
    assert (other["SKU-A"]["deducted"], other["SKU-A"]["added"]) == (0, 0)

    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="ws@x.com"
    )
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="wo@x.com"
    )
    assert (await outsider.get(f"{URL}/warehouse-stock")).status_code == 403
    r = await reader.get(f"{URL}/warehouse-stock")
    assert r.status_code == 200 and r.json()["data"]["totals"]["deducted"] == 6


async def test_nimbuspost_scans_count_by_status_code(world: World):
    shipment_id, _ = await world.parcel(confirm=False)
    await _scan(
        world,
        shipment_id,
        "Picked",
        at(8),
        source="nimbuspost_webhook",
        raw={"status_code": "PKD"},
    )
    other, _ = await world.parcel(confirm=False)
    await _scan(
        world,
        other,
        "Rto out for delivery",
        at(8),
        source="nimbuspost_webhook",
        raw={"status_code": "RT-OFD"},
    )  # a return leg, not a pickup

    [row] = (await _rows(world))["items"]

    assert row["shipment_id"] == str(shipment_id) and row["courier"] == "NimbusPost"


async def test_unmatched_awbs_are_listed_not_dropped(world: World):
    sr = Integration(
        name="Shiprocket", code="shiprocket", type=IntegrationType.COURIER, enabled=True
    )
    world.db.add(sr)
    await world.db.flush()
    ist = timedelta(hours=5, minutes=30)

    def delivery(n, status, when_ist: datetime, message=f"{UNMATCHED}LOST"):
        return WebhookEvent(
            integration_id=sr.id,
            event_type="tracking",
            external_event_id=f"e{n}",
            external_resource_id="LOSTAWB",
            received_at=when_ist - ist + timedelta(minutes=2),
            status=WebhookEventStatus.IGNORED,
            error_message=message,
            payload={
                "awb": "LOSTAWB",
                "current_status": status,
                "current_timestamp": when_ist.strftime("%Y-%m-%d %H:%M:%S"),
                "customer_name": "never read",
            },
        )

    day_ist = datetime(2026, 12, 10, tzinfo=UTC)  # wall clock digits of IST
    world.db.add_all(
        [
            delivery(1, "PICKED UP", day_ist + timedelta(hours=9)),
            delivery(2, "PICKED UP", day_ist + timedelta(hours=10)),  # same AWB again
            delivery(3, "IN TRANSIT", day_ist + timedelta(hours=11)),  # not relevant
            delivery(4, "PICKED UP", day_ist - timedelta(hours=1)),  # previous IST day
        ]
    )
    await world.db.commit()

    [entry] = await svc.unmatched_deliveries(world.db, DAY)

    assert entry["awb"] == "LOSTAWB" and entry["latest_status"] == "picked_up"
    assert entry["deliveries"] == 2 and entry["courier"] == "Shiprocket"
    assert "customer_name" not in entry
    assert (await svc.day_summary(world.db, DAY))["unmatched_awbs"] == 1


async def test_summary_counts_shipments_and_actual_ledger_rows(world: World):
    for status in ("PICKED UP", "PICKED UP", "RTO DELIVERED"):
        sid, _ = await world.parcel(confirm=False)
        await _scan(world, sid, status, at(10))
        await _scan(world, sid, status, at(11))  # duplicates do not double-count

    summary = await svc.day_summary(world.db, DAY)

    assert (summary["picked_up_shipments"], summary["rto_delivered_shipments"]) == (2, 1)
    assert summary["deductions"] == {"entries": 0, "units": 0}  # no stock moved
    assert summary["additions"] == {"entries": 0, "units": 0}


async def test_endpoint_filters_pages_and_stays_protected(
    world: World, client, make_authenticated_client, db_session
):
    for hours in range(5):
        sid, _ = await world.parcel(confirm=False)
        await _scan(world, sid, "PICKED UP", at(hours + 1))
    rto, rto_awb = await world.parcel(confirm=False)
    await _scan(world, rto, "RTO DELIVERED", at(20))

    assert (await client.get(f"{URL}/courier-day")).status_code == 401
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="o@x.com"
    )
    assert (await outsider.get(f"{URL}/courier-day")).status_code == 403
    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="r@x.com"
    )

    async def get(**params):
        r = await reader.get(f"{URL}/courier-day", params={"day": DAY.isoformat(), **params})
        assert r.status_code == 200, r.text
        return r.json()["data"]

    assert (await get())["total_items"] == 6
    assert (await get(status="picked_up"))["total_items"] == 5
    assert (await get(status="rto_delivered"))["items"][0]["awb"] == rto_awb
    assert (await get(q=rto_awb))["total_items"] == 1
    first, second = await get(page_size=4), await get(page_size=4, page=2)
    assert (len(first["items"]), len(second["items"])) == (4, 2)
    assert not {r["shipment_id"] for r in first["items"]} & {
        r["shipment_id"] for r in second["items"]
    }
    assert (await reader.get(f"{URL}/courier-day", params={"status": "x"})).status_code == 422
    # Any earlier day is history: it carries that day's own totals.
    past = await get()
    assert past["day"] == DAY.isoformat()
    summary = past["summary"]
    assert (summary["picked_up_shipments"], summary["rto_delivered_shipments"]) == (5, 1)
    # totals ignore the filter
    assert (await get(status="picked_up"))["summary"]["picked_up_shipments"] == 5
    future = (date.today() + timedelta(days=2)).isoformat()
    assert (await reader.get(f"{URL}/courier-day", params={"day": future})).status_code == 422
    summary = (await reader.get(f"{URL}/summary")).json()["data"]
    assert set(summary["today"]) >= {
        "picked_up_shipments",
        "rto_delivered_shipments",
        "deductions",
        "additions",
        "unmatched_awbs",
    }


# ------------------------------------------------- verified SKU table


async def test_expected_units_come_from_the_verified_sku_table(world: World):
    order_id, _ = await world.order(("AW-SG-GM-60", 2), ("AW-HM-PN-180", 1), ("UNKNOWN-SKU", 1))
    shipment_id, _ = await world.shipment(order_id)
    await _scan(world, shipment_id, "PICKED UP", at(9))

    [row] = (await _rows(world))["items"]

    assert sorted((e["product"], e["unit"], e["units"]) for e in row["expected"]) == [
        ("Paan Flavour", "Outer", 3),
        ("Sleep Gummies (30)", "Outer", 4),
    ]
    assert "not_in_sku_table" in row["issues"]
    assert row["deducted"] == [] and row["stock_status"] == "no_movement"  # expected is not moved


async def test_the_verified_table_plan_converts_herbal_masala_to_its_stocked_record(world: World):
    await world.item("AW-SG-GM-30", stock=10)
    paan = await world.item("AW-HM-PN-180", stock=100)
    await world.item("AW-HM-PN-60", stock=0)  # an empty pack record is ignored
    await world.item("AW-HM-CR-60", stock=5)
    await world.item("AW-HM-CR-180", stock=7)  # Gutka split across two records

    plan = await ShipmentStockService(world.db, await world.user()).verified_table_plan()
    by_sku = {e["sku"]: e for e in plan["items"]}

    assert by_sku["AW-SG-GM-60"]["state"] == "ready"
    # Every product is counted in Outers: smallest pack 1, then 2, then 3.
    assert (by_sku["AW-SG-GM-60"]["units_per_sale"], by_sku["AW-SG-GM-60"]["unit"]) == (2, "Outer")
    assert by_sku["AW-SG-GM-60"]["stock_sku"] == "AW-SG-GM-30"
    # 1 Outer = 60 pouches: 60/120/180 packs are 1/2/3 Outers of the stocked 180-pack
    # record, and the store's bulk order is 21 Outers.
    for sku, units in (
        ("AW-HM-PN-60", 1),
        ("AW-HM-PN-120", 2),
        ("AW-HM-PN-180", 3),
        ("AW-HM-PN-21", 21),
    ):
        e = by_sku[sku]
        assert (e["state"], e["unit"], e["units_per_sale"]) == ("ready", "Outer", units)
        assert (e["stock_sku"], e["stock_item_id"]) == ("AW-HM-PN-180", str(paan))
    assert by_sku["AW-HM-CR-60"]["state"] == "held"
    assert "split across 2" in by_sku["AW-HM-CR-60"]["reason"]
    assert by_sku["AW-HM-RG-60"]["state"] == "held"  # no stock at all
    assert by_sku["AW-LC-TB-30"]["state"] == "held"  # no IMS stock record
    assert "No active IMS stock record" in by_sku["AW-LC-TB-30"]["reason"]


async def test_applying_the_table_approves_ready_skus_and_replaces_differing_rules(world: World):
    sg = await world.item("AW-SG-GM-30", stock=10)
    bf = await world.item("AW-BF-CP-30", stock=10)
    await world.approve("AW-BF-CP-30", ("AW-BF-CP-30", 2))  # a different, existing rule
    service = ShipmentStockService(world.db, await world.user())

    before = {e["sku"]: e["state"] for e in (await service.verified_table_plan())["items"]}
    assert before["AW-BF-CP-30"] == "replace"
    result = await service.apply_verified_table()

    assert result["failed"] == []
    assert sorted(result["approved"]) == sorted(
        ["AW-SG-GM-30", "AW-SG-GM-60", "AW-SG-GM-90", "AW-BF-CP-30", "AW-BF-CP-60", "AW-BF-CP-90"]
    )
    rules = {r["sku"]: r for r in await service.list_sku_rules() if r["approved"]}
    assert [
        (c["ims_item_id"], c["units_per_sale"], c["count_unit"])
        for c in rules["AW-SG-GM-90"]["components"]
    ] == [(str(sg), 3, "Outer")]
    # Brain Fuel "Pack of 1" (60 capsules) is 1 Outer: the old rule (2) is replaced.
    assert [
        (c["ims_item_id"], c["units_per_sale"], c["count_unit"])
        for c in rules["AW-BF-CP-30"]["components"]
    ] == [(str(bf), 1, "Outer")]
    by_sku = {e["sku"]: e["state"] for e in result["plan"]["items"]}
    assert by_sku["AW-SG-GM-60"] == "approved" and by_sku["AW-BF-CP-30"] == "approved"
    assert by_sku["AW-HM-PN-60"] == "held"
    assert await world.balance("SKU-A") == 100  # no stock moved
    # Applying again changes nothing.
    assert (await service.apply_verified_table())["approved"] == []


async def test_applying_the_table_maps_herbal_masala_packs_to_outers(world: World):
    paan = await world.item("AW-HM-PN-180", stock=100)
    service = ShipmentStockService(world.db, await world.user())

    result = await service.apply_verified_table()

    assert sorted(result["approved"]) == [
        "AW-HM-PN-120",
        "AW-HM-PN-180",
        "AW-HM-PN-21",
        "AW-HM-PN-60",
    ]
    rules = {r["sku"]: r for r in await service.list_sku_rules() if r["approved"]}
    assert [
        (rules[s]["components"][0]["ims_item_id"], rules[s]["components"][0]["units_per_sale"])
        for s in ("AW-HM-PN-60", "AW-HM-PN-120", "AW-HM-PN-180", "AW-HM-PN-21")
    ] == [(str(paan), 1), (str(paan), 2), (str(paan), 3), (str(paan), 21)]
    assert {rules[s]["components"][0]["count_unit"] for s in rules} == {"Outer"}
    assert await world.balance("AW-HM-PN-180") == 100  # no stock moved


async def test_verified_table_endpoints_need_permission_and_confirmation(
    world: World, make_authenticated_client, db_session
):
    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="vr@x.com"
    )
    manager = await make_authenticated_client(
        db_session, permission_codes=["ims.read", "ims.manage"], email="vm@x.com"
    )
    assert (await reader.get(f"{URL}/sku-rules/verified-table")).status_code == 200
    assert (
        await reader.post(f"{URL}/sku-rules/verified-table", json={"confirmed": True})
    ).status_code == 403
    assert (await manager.post(f"{URL}/sku-rules/verified-table", json={})).status_code == 422
    r = await manager.post(f"{URL}/sku-rules/verified-table", json={"confirmed": True})
    assert r.status_code == 200 and r.json()["data"]["approved"] == []  # no stock records: all held
