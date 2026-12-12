"""Stock transfers can be dated, and a product can be removed once it holds no stock."""

from __future__ import annotations

from datetime import timedelta

import pytest
from app.core.timezone import ist_today
from app.models.ims import ImsItem
from sqlalchemy import select

from tests.test_ims import _packaging_item, _qty, _seed_stock, _setup, key
from tests.test_ims_stock_consistency import _record

pytestmark = pytest.mark.asyncio

IMS = "/api/v1/ims"


def _body(wh, item, qty=20, **extra):
    return {
        "idempotency_key": key(),
        "source_warehouse_id": wh["251"],
        "destination_warehouse_id": wh["402"],
        "lines": [{"item_id": item, "quantity": qty}],
        **extra,
    }


async def test_a_transfer_can_be_dated_to_an_earlier_day(db_session, make_authenticated_client):
    mgr, wh = await _setup(db_session, make_authenticated_client)
    item, _ = await _packaging_item(mgr)
    await _seed_stock(mgr, wh["251"], item, 100)
    day = ist_today() - timedelta(days=3)

    r = await mgr.post(f"{IMS}/transfers", json=_body(wh, item, transfer_date=day.isoformat()))

    assert r.status_code == 201, r.text
    t = r.json()["data"]
    assert t["created_at"].startswith(day.isoformat())  # history shows the transfer day
    moves = (await mgr.get(f"{IMS}/ledger?reference_no={t['reference_no']}")).json()["data"][
        "items"
    ]
    assert {m["occurred_at"][:10] for m in moves} == {day.isoformat()}  # both ledger legs
    assert await _qty(mgr, wh["251"], item) == 80 and await _qty(mgr, wh["402"], item) == 20
    # The date filter finds it on that day only.
    on_day = f"{IMS}/transfers?date_from={day}&date_to={day}"
    assert (await mgr.get(on_day)).json()["data"]["total_items"] == 1
    today = ist_today().isoformat()
    assert (await mgr.get(f"{IMS}/transfers?date_from={today}&date_to={today}")).json()["data"][
        "total_items"
    ] == 0


async def test_a_transfer_without_a_date_or_dated_today_happens_now(
    db_session, make_authenticated_client
):
    mgr, wh = await _setup(db_session, make_authenticated_client)
    item, _ = await _packaging_item(mgr)
    await _seed_stock(mgr, wh["251"], item, 100)
    today = ist_today().isoformat()

    plain = await mgr.post(f"{IMS}/transfers", json=_body(wh, item, 10))
    dated = await mgr.post(f"{IMS}/transfers", json=_body(wh, item, 10, transfer_date=today))

    assert plain.status_code == dated.status_code == 201
    assert await _qty(mgr, wh["402"], item) == 20
    assert (await mgr.get(f"{IMS}/transfers?date_from={today}&date_to={today}")).json()["data"][
        "total_items"
    ] == 2


async def test_a_transfer_cannot_be_dated_in_the_future(db_session, make_authenticated_client):
    mgr, wh = await _setup(db_session, make_authenticated_client)
    item, _ = await _packaging_item(mgr)
    await _seed_stock(mgr, wh["251"], item, 100)
    tomorrow = (ist_today() + timedelta(days=1)).isoformat()

    r = await mgr.post(f"{IMS}/transfers", json=_body(wh, item, transfer_date=tomorrow))

    assert r.status_code == 422
    assert "future" in r.text
    assert await _qty(mgr, wh["251"], item) == 100  # nothing moved


async def test_a_product_with_stock_cannot_be_removed(db_session, make_authenticated_client):
    mgr, wh = await _setup(db_session, make_authenticated_client)
    item, _ = await _packaging_item(mgr)
    await _seed_stock(mgr, wh["251"], item, 5)

    r = await mgr.post(f"{IMS}/items/{item}/remove-product", json={})

    assert r.status_code == 422
    assert "still has 5" in r.text
    assert (await _qty(mgr, wh["251"], item)) == 5


async def test_removing_a_product_hides_all_its_records_and_keeps_history(
    db_session, make_authenticated_client
):
    mgr, wh = await _setup(db_session, make_authenticated_client)
    small = await _record(db_session, "RM-30", "v1", "p1", "Remove Me — 30")
    big = await _record(db_session, "RM-60", "v2", "p1", "Remove Me — 60")
    await _seed_stock(mgr, wh["251"], big, 10)
    # Stock sits on the 60-pack: removing through the 30-pack is refused too.
    assert (await mgr.post(f"{IMS}/items/{small}/remove-product", json={})).status_code == 422
    out = await mgr.post(
        f"{IMS}/stock/adjustments",
        json={
            "idempotency_key": key(),
            "warehouse_id": wh["251"],
            "item_id": big,
            "adjustment_type": "decrease",
            "quantity": 10,
            "reason": "test count",
        },
    )
    assert out.status_code == 201, out.text

    r = await mgr.post(f"{IMS}/items/{small}/remove-product", json={})

    assert r.status_code == 200, r.text
    assert r.json()["data"]["removed_records"] == 2
    items = (
        await db_session.execute(select(ImsItem).where(ImsItem.sku.in_(["RM-30", "RM-60"])))
    ).scalars()
    assert all(not i.is_active for i in items)
    stock = (await mgr.get(f"{IMS}/stock")).json()["data"]["items"]
    assert not [row for row in stock if "Remove Me" in row["name"]]
    ledger = (await mgr.get(f"{IMS}/ledger?item_id={big}")).json()["data"]["total_items"]
    assert ledger >= 2  # opening stock and the adjustment: history is kept
