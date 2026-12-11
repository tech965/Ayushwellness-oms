"""Courier Stock Automation > Inventory History: one list of warehouse 402
deductions and confirmed RTO additions, read from the IMS ledger."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from app.models.ims import ImsLedger
from app.models.ims_shipment_stock import ImsShipmentMovement
from app.models.shipment import ShipmentEvent
from app.services.ims_shipment_stock_service import ShipmentStockService, sweep
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import START, World, activate, hold_automatic_rto

pytestmark = pytest.mark.asyncio

URL = "/api/v1/ims/shipment-stock"
OFD = "OUT FOR DELIVERY"


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100, other_stock=50)
    await w.approve("SKU-A", ("SKU-A", 3))  # 1 sold = 3 units
    await w.item("SKU-B", stock=40)
    await w.approve("SKU-B", ("SKU-B", 1))
    return w


@pytest.fixture
async def reader(db_session, make_authenticated_client):
    return await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="reader@x.com"
    )


async def _history(client, **params) -> dict:
    r = await client.get(f"{URL}/history", params=params)
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def _return(w: World, shipment_id, sellable: int, damaged: int = 0):
    [move] = await w.movements(shipment_id)
    return await ShipmentStockService(w.db, await w.user()).confirm_return(
        shipment_id,
        [{"movement_id": move.id, "sellable_quantity": sellable, "damaged_quantity": damaged}],
        None,
    )


async def test_a_deduction_is_a_negative_movement_with_its_details(world: World, reader):
    shipment_id, awb = await world.parcel("SKU-A", 2)  # 6 units
    await world.travel(awb, "PICKED UP", OFD)

    data = await _history(reader)

    [row] = data["items"]
    assert (row["kind"], row["event_type"]) == ("deduction", "shipment_out")
    assert (row["quantity_change"], row["quantity"]) == (-6, 6)
    assert row["warehouse_code"] == "402"
    assert row["sku"] == "SKU-A" and row["awb"] == awb and row["order_number"]
    assert row["courier"] == "Shiprocket"
    assert "SKU-A" in row["product"]
    assert data["totals"] == {"deducted_units": 6, "added_units": 0}
    assert data["total_items"] == 1


async def test_rto_delivered_alone_is_not_an_addition_until_receipt_is_confirmed(
    world: World, reader
):
    shipment_id, awb = await world.parcel("SKU-A", 2)
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")

    before = await _history(reader)
    assert [r["kind"] for r in before["items"]] == ["deduction"]  # no addition row
    assert (await _history(reader, kind="restoration"))["items"] == []
    assert before["totals"]["added_units"] == 0

    await _return(world, shipment_id, 5, 1)  # 5 sellable, 1 damaged

    after = await _history(reader)
    assert [(r["kind"], r["quantity_change"]) for r in after["items"]] == [
        ("restoration", 5),
        ("deduction", -6),
    ]  # one chronological list, newest first
    assert after["totals"] == {"deducted_units": 6, "added_units": 5}
    [back] = (await _history(reader, kind="restoration"))["items"]
    assert back["event_type"] == "shipment_return_in" and back["original_reference_no"]
    assert (await _history(reader, kind="deduction"))["total_items"] == 1


async def test_only_warehouse_402_rows_are_listed(world: World, reader):
    shipment_id, awb = await world.parcel("SKU-A", 1)
    await world.travel(awb, "PICKED UP", OFD)
    # A stock-in and a transfer elsewhere are not courier movements; and a courier
    # ledger row that (by some old data) sits in another warehouse is not listed.
    other_id, other_awb = await world.parcel("SKU-B", 1)
    await world.travel(other_awb, "PICKED UP", OFD)
    [moved] = await world.movements(other_id)
    await world.db.execute(
        update(ImsLedger.__table__)
        .where(ImsLedger.__table__.c.shipment_movement_id == moved.id)
        .values(warehouse_id=world.w251)
    )
    await world.db.commit()
    world.db.expire_all()

    data = await _history(reader)

    assert data["total_items"] == 1
    assert {r["warehouse_code"] for r in data["items"]} == {"402"}


async def test_duplicate_webhooks_and_replays_never_duplicate_history(world: World, reader):
    shipment_id, awb = await world.parcel("SKU-A", 1)
    for _ in range(3):
        await world.travel(awb, "PICKED UP", OFD)
    await world.webhook(awb, "RTO DELIVERED", 90)
    await world.webhook(awb, "RTO DELIVERED", 90)
    await _return(world, shipment_id, 3)
    for _ in range(2):
        await world.webhook(awb, "RTO DELIVERED", 99)
        await sweep(_TestSessionLocal)

    data = await _history(reader)

    assert sorted(r["kind"] for r in data["items"]) == ["deduction", "restoration"]
    assert data["totals"] == {"deducted_units": 3, "added_units": 3}


async def test_imported_history_and_unconfirmed_parcels_create_no_movements(world: World, reader):
    shipment_id, awb = await world.parcel("SKU-A", 1)
    world.db.add_all(
        ShipmentEvent(
            shipment_id=shipment_id,
            status=s,
            source="shiprocket_history",
            event_timestamp=START + timedelta(hours=h),
        )
        for s, h in (("PICKED UP", 24), ("DELIVERED", 48))
    )
    await world.db.commit()
    await ShipmentStockService(world.db).reconcile(shipment_id)
    await sweep(_TestSessionLocal)

    assert (await _history(reader))["items"] == []
    assert (await world.db.execute(select(ImsShipmentMovement))).first() is None


async def test_filters_search_dates_and_pagination(world: World, reader):
    ids = []
    for sku in ("SKU-A", "SKU-A", "SKU-B"):
        sid, awb = await world.parcel(sku, 1)
        await world.travel(awb, "PICKED UP", OFD)
        ids.append((sid, awb))
    await world.webhook(ids[0][1], "RTO DELIVERED", 90)
    await _return(world, ids[0][0], 3)  # one addition among three deductions

    assert (await _history(reader))["total_items"] == 4
    assert (await _history(reader, kind="deduction"))["total_items"] == 3
    assert (await _history(reader, kind="restoration"))["total_items"] == 1
    assert (await _history(reader, q=ids[2][1]))["total_items"] == 1  # by AWB
    assert (await _history(reader, q="SKU-B"))["total_items"] == 1  # by SKU
    assert (await _history(reader, q="Product SKU-A"))["total_items"] == 3  # by product name
    assert (await _history(reader, q="no-such-thing"))["items"] == []

    # The filter works in IST days; the timestamp is UTC (a day behind before 05:30 IST).
    occurred = datetime.fromisoformat((await _history(reader))["items"][0]["occurred_at"])
    today = occurred.astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
    assert (await _history(reader, date_from=today, date_to=today))["total_items"] == 4
    assert (await _history(reader, date_from="2000-01-01", date_to="2000-01-02"))["items"] == []

    first = await _history(reader, page_size=3, page=1)
    second = await _history(reader, page_size=3, page=2)
    assert (len(first["items"]), len(second["items"]), first["total_items"]) == (3, 1, 4)
    assert not {r["ledger_id"] for r in first["items"]} & {r["ledger_id"] for r in second["items"]}
    assert first["totals"] == second["totals"]  # totals cover the filtered set, not the page


async def test_summary_counts_units_and_awaiting_receipts(world: World, reader):
    first_id, first_awb = await world.parcel("SKU-A", 2)  # 6 units, returns and is received
    await world.travel(first_awb, "PICKED UP", OFD, "RTO DELIVERED")
    await _return(world, first_id, 4, 2)
    second_id, second_awb = await world.parcel("SKU-B", 3)  # 3 units, return not yet received
    await world.travel(second_awb, "PICKED UP", OFD, "RTO DELIVERED")

    r = await reader.get(f"{URL}/summary")

    assert r.status_code == 200
    data = r.json()["data"]
    assert data["deductions"] == {"entries": 2, "units": 9}
    assert data["additions"] == {"entries": 1, "units": 4}
    assert data["awaiting_receipt"] == 1
    assert data["warehouse_code"] == "402" and data["test_entries"] == 0


async def test_history_and_summary_stay_protected(
    world: World, client, make_authenticated_client, db_session
):
    for path in ("/history", "/summary"):
        assert (await client.get(f"{URL}{path}")).status_code == 401
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="out@x.com"
    )
    for path in ("/history", "/summary"):
        assert (await outsider.get(f"{URL}{path}")).status_code == 403
    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="rd@x.com"
    )
    assert (await reader.get(f"{URL}/history", params={"kind": "bogus"})).status_code == 422
    # Reading never changes stock.
    assert await world.balance("SKU-A") == 100


async def test_test_data_is_labelled_not_hidden(world: World, reader):
    order_id, rows = await world.order(("SKU-A", 1))
    shipment_id, awb = await world.shipment(order_id, awb="DEMO-AWB-1")
    await world.confirm(shipment_id, {rows["SKU-A"]: 1})
    await world.travel(awb, "PICKED UP", OFD)

    [row] = (await _history(reader))["items"]
    assert row["looks_like_test_data"] is True
    assert (await reader.get(f"{URL}/summary")).json()["data"]["test_entries"] == 1
